#!/usr/bin/env python3
"""
INIM KNX Bridge
---------------
Tunneling server KNXnet/IP per la centrale INIM (PrimeLAN)  <->  KNXnet/IP Routing
(multicast 224.0.23.12:3671) verso Home Assistant.

- Accetta la connessione tunnel della centrale e la "riprende" anche dopo un riavvio
  del ponte (canale e numero di sequenza salvati in /data/state.json).
- Inoltra i telegrammi della centrale a HA via routing, e i comandi di HA alla centrale.
- Pubblica su un indirizzo di gruppo lo stato di collegamento della centrale.
"""
import asyncio
import json
import logging
import os
import socket
import struct
import time

OPTIONS_FILE = "/data/options.json"
STATE_FILE = "/data/state.json"
CACHE_FILE = "/data/cache.json"
MCAST_GRP = "224.0.23.12"
MCAST_PORT = 3671

# Servizi KNXnet/IP
CONNECT_REQ, CONNECT_RES = 0x0205, 0x0206
CONNSTATE_REQ, CONNSTATE_RES = 0x0207, 0x0208
DISCONNECT_REQ, DISCONNECT_RES = 0x0209, 0x020A
TUNNEL_REQ, TUNNEL_ACK = 0x0420, 0x0421
ROUTING_IND = 0x0530

log = logging.getLogger("bridge")


# ----------------------------------------------------------------- utilità
def load_options():
    opts = {
        "tunnel_port": 3671,
        "client_address": "1.1.251",
        "bridge_address": "1.1.249",
        "status_ga": "15/7/255",
        "local_ip": "",
        "panel_ip": "",
        "sync_ga": "0/7/255",
        "log_telegrams": True,
    }
    try:
        with open(OPTIONS_FILE) as f:
            opts.update({k: v for k, v in json.load(f).items() if v is not None})
    except FileNotFoundError:
        pass
    return opts


def ia_bytes(s):
    a, l, d = (int(x) for x in s.split("."))
    return bytes([(a << 4) | l, d])


def ga_bytes(s):
    m, mi, sub = (int(x) for x in s.split("/"))
    return bytes([(m << 3) | mi, sub])


def ia_str(b):
    return f"{b[0] >> 4}.{b[0] & 15}.{b[1]}"


def ga_str(b):
    return f"{b[0] >> 3}/{b[0] & 7}/{b[1]}"


def frame(service, body):
    return struct.pack("!BBHH", 6, 0x10, service, 6 + len(body)) + body


def hpai(ip, port):
    return bytes([8, 1]) + socket.inet_aton(ip) + struct.pack("!H", port)


def detect_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # nessun pacchetto inviato, serve solo a scegliere l'interfaccia
        return s.getsockname()[0]
    finally:
        s.close()


def describe(cemi):
    """Descrizione leggibile di un telegramma cEMI (solo per il log)."""
    try:
        o = 2 + cemi[1]
        ctrl2 = cemi[o + 1]
        src = ia_str(cemi[o + 2:o + 4])
        dst_b = cemi[o + 4:o + 6]
        dst = ga_str(dst_b) if ctrl2 & 0x80 else ia_str(dst_b)
        npdu_len = cemi[o + 6]
        apci = ((cemi[o + 7] & 0x03) << 8) | cemi[o + 8]
        kind = {0x000: "Read", 0x040: "Response", 0x080: "Write"}.get(apci & 0x3C0, f"APCI {apci:#x}")
        if kind == "Read":
            val = ""
        elif npdu_len == 1:
            val = str(cemi[o + 8] & 0x3F)
        else:
            val = cemi[o + 9:].hex(" ")
        return f"{src} -> {dst} {kind} {val}".rstrip()
    except Exception:
        return cemi.hex(" ")


# ----------------------------------------------------------------- protocolli UDP
class TunnelProto(asyncio.DatagramProtocol):
    def __init__(self, bridge):
        self.bridge = bridge

    def datagram_received(self, data, addr):
        self.bridge.on_tunnel(data, addr)


class RoutingProto(asyncio.DatagramProtocol):
    def __init__(self, bridge):
        self.bridge = bridge

    def datagram_received(self, data, addr):
        self.bridge.on_routing(data, addr)


# ----------------------------------------------------------------- ponte
class Bridge:
    def __init__(self, opts):
        self.opts = opts
        self.local_ip = opts["local_ip"] or detect_local_ip()
        self.port = int(opts["tunnel_port"])
        self.client_ia = ia_bytes(opts["client_address"])
        self.bridge_ia = ia_bytes(opts["bridge_address"])
        self.status_ga = ga_bytes(opts["status_ga"]) if opts.get("status_ga") else None
        self.log_tg = bool(opts["log_telegrams"])
        self.panel_ip = (opts.get("panel_ip") or "").strip()
        self.rejected = set()     # client rifiutati (per non ripetere il log)
        self.sync_ga = ga_bytes(opts["sync_ga"]) if opts.get("sync_ga") else None
        self.cache = {}           # "ga" (hex) -> cEMI dell'ultimo valore inviato dalla centrale
        self.cache_dirty = False
        self.need_sync = False    # chiedere il SYNC alla centrale al primo contatto
        self.missing = set()      # letture di HA senza valore in memoria
        self.missing_task = None

        self.client = None        # (ip, porta) della centrale
        self.channel = None       # canale tunnel
        self.tx_seq = 0           # prossima sequenza verso la centrale
        self.rx_seq = None        # ultima sequenza ricevuta dalla centrale
        self.last_seen = 0.0      # ultimo pacchetto ricevuto dalla centrale
        self.pending = {}         # seq -> future in attesa di ACK
        self.send_lock = asyncio.Lock()
        self.echo = []            # (bytes, t) inviati in multicast, per scartare l'eco
        self.published = None     # ultimo stato pubblicato su status_ga
        self.tunnel = None
        self.routing = None
        self.load_state()
        self.load_cache()
        self.need_sync = self.channel is not None  # ripresa dopo un riavvio: stati da rinfrescare

    # ---------------- stato persistente
    def load_state(self):
        try:
            with open(STATE_FILE) as f:
                st = json.load(f)
            self.client = tuple(st["client"]) if st.get("client") else None
            self.channel = st.get("channel")
            self.tx_seq = int(st.get("tx_seq", 0))
            if self.client and not self.allowed(self.client):
                log.info("Stato salvato di %s ignorato (non e' la centrale)", self.client[0])
                self.client, self.channel, self.tx_seq = None, None, 0
            log.info("Stato ripristinato: centrale %s, canale %s, seq %s",
                     self.client, self.channel, self.tx_seq)
        except FileNotFoundError:
            log.info("Nessuno stato salvato: attendo la centrale")
        except Exception as e:
            log.warning("Stato salvato non leggibile (%s): riparto da zero", e)

    def load_cache(self):
        try:
            with open(CACHE_FILE) as f:
                self.cache = {k: bytes.fromhex(v) for k, v in json.load(f).items()}
            log.info("Memoria stati: %s indirizzi", len(self.cache))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("Memoria stati non leggibile (%s): riparto vuota", e)

    async def cache_saver(self):
        while True:
            await asyncio.sleep(5)
            if self.cache_dirty:
                self.cache_dirty = False
                try:
                    tmp = CACHE_FILE + ".tmp"
                    with open(tmp, "w") as f:
                        json.dump({k: v.hex() for k, v in self.cache.items()}, f)
                    os.replace(tmp, CACHE_FILE)
                except Exception as e:
                    log.warning("Impossibile salvare la memoria stati: %s", e)

    def remember(self, cemi):
        """Memorizza il valore di un Write/Response di gruppo inviato dalla centrale."""
        o = 2 + cemi[1]
        if not cemi[o + 1] & 0x80:
            return
        apci = ((cemi[o + 7] & 0x03) << 8) | cemi[o + 8]
        if apci & 0x3C0 not in (0x040, 0x080):
            return
        key = cemi[o + 4:o + 6].hex()
        if self.cache.get(key) != bytes(cemi):
            self.cache[key] = bytes(cemi)
            self.cache_dirty = True

    def answer_read(self, dst):
        """Risponde a una lettura di HA con il valore in memoria. True se ha risposto."""
        if self.status_ga and dst == self.status_ga:
            cemi = bytes([0x29, 0x00, 0xBC, 0xE0]) + self.bridge_ia + self.status_ga + \
                bytes([0x01, 0x00, 0x40 | (1 if self.connected else 0)])
            self.send_routing(cemi)
            return True
        cached = self.cache.get(dst.hex())
        if not cached:
            return False
        resp = bytearray(cached)
        resp[0] = 0x29
        o = 2 + resp[1]
        resp[o + 8] = (resp[o + 8] & 0x3F) | 0x40  # Write -> Response
        self.send_routing(bytes(resp))
        if self.log_tg:
            log.info("Memoria -> HA   %s", describe(resp))
        return True

    def report_missing(self):
        self.missing_task = None
        if self.missing:
            log.info("Letture di HA senza valore in memoria (%s indirizzi, es. %s): arriveranno "
                     "al prossimo invio della centrale o al SYNC",
                     len(self.missing), ", ".join(sorted(self.missing)[:5]))
            self.missing.clear()

    async def request_sync(self):
        if not self.sync_ga:
            return
        cemi = bytes([0x29, 0x00, 0xBC, 0xE0]) + self.bridge_ia + self.sync_ga + bytes([0x01, 0x00, 0x81])
        log.info("Chiedo alla centrale di rimandare tutti gli stati (SYNC su %s)", ga_str(self.sync_ga))
        await self.send_to_client(cemi)

    def save_state(self):
        try:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"client": list(self.client) if self.client else None,
                           "channel": self.channel, "tx_seq": self.tx_seq}, f)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            log.warning("Impossibile salvare lo stato: %s", e)

    def allowed(self, addr):
        """Il tunnel e' riservato alla centrale: HA (stesso IP del ponte) deve usare il routing."""
        if self.panel_ip:
            return addr[0] == self.panel_ip
        return addr[0] != self.local_ip

    def reject(self, addr):
        if addr[0] not in self.rejected:
            self.rejected.add(addr[0])
            if addr[0] == self.local_ip:
                log.warning("Home Assistant (%s) prova a collegarsi in Tunneling: va configurata "
                            "l'integrazione KNX in Routing. Collegamento rifiutato.", addr[0])
            else:
                log.warning("Collegamento da %s rifiutato (panel_ip = %s)", addr[0], self.panel_ip)

    @property
    def connected(self):
        return self.channel is not None and time.monotonic() - self.last_seen < 150

    # ---------------- avvio
    async def start(self):
        loop = asyncio.get_running_loop()
        # Socket del tunnel legato all'IP preciso di HA: se la porta e' 3671, HA in
        # routing ascolta sulla stessa porta (indirizzo generico) e i pacchetti unicast
        # della centrale vanno comunque al socket piu' specifico, cioe' a questo.
        t = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t.bind((self.local_ip, self.port))
        t.setblocking(False)
        self.tunnel, _ = await loop.create_datagram_endpoint(lambda: TunnelProto(self), sock=t)

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        s.bind((MCAST_GRP, MCAST_PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(MCAST_GRP) + socket.inet_aton(self.local_ip))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.local_ip))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 16)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)  # HA gira sullo stesso host
        s.setblocking(False)
        self.routing, _ = await loop.create_datagram_endpoint(lambda: RoutingProto(self), sock=s)

        log.info("Ponte avviato: tunnel su %s:%s, routing %s:%s",
                 self.local_ip, self.port, MCAST_GRP, MCAST_PORT)
        asyncio.create_task(self.watchdog())
        asyncio.create_task(self.cache_saver())

    # ---------------- lato centrale (tunnel)
    def send_tunnel(self, pkt, addr):
        self.tunnel.sendto(pkt, addr)

    def adopt(self, ch, addr, why):
        if self.channel != ch or self.client != addr:
            log.info("Riprendo il collegamento della centrale %s:%s canale %s (%s)",
                     addr[0], addr[1], ch, why)
            self.channel, self.client = ch, addr
            self.rx_seq = None
            self.save_state()
            self.need_sync = True
        if self.need_sync:
            self.need_sync = False
            asyncio.get_running_loop().call_later(2, lambda: asyncio.ensure_future(self.request_sync()))

    def on_tunnel(self, data, addr):
        if len(data) < 6 or data[0] != 6 or data[1] != 0x10:
            return
        svc = struct.unpack("!H", data[2:4])[0]
        body = data[6:]

        if not self.allowed(addr):
            self.reject(addr)
            if svc == CONNECT_REQ:  # risposta: nessuna connessione disponibile
                self.send_tunnel(frame(CONNECT_RES, bytes([0, 0x24])), addr)
            elif svc == CONNSTATE_REQ:  # canale non valido: il client si stacca
                self.send_tunnel(frame(CONNSTATE_RES, bytes([body[0], 0x21])), addr)
            return

        if self.client is not None and addr == self.client:
            self.last_seen = time.monotonic()  # qualsiasi pacchetto della centrale e' segno di vita

        if svc == CONNECT_REQ:
            new_ch = (self.channel or 0) % 255 + 1
            self.channel, self.client = new_ch, addr
            self.tx_seq, self.rx_seq = 0, None
            self.last_seen = time.monotonic()
            self.need_sync = False  # al collegamento la centrale manda gia' tutti gli stati
            self.save_state()
            resp = bytes([new_ch, 0x00]) + hpai(self.local_ip, self.port) + bytes([4, 4]) + self.client_ia
            self.send_tunnel(frame(CONNECT_RES, resp), addr)
            log.info("Centrale collegata da %s:%s, canale %s", addr[0], addr[1], new_ch)

        elif svc == CONNSTATE_REQ:
            ch = body[0]
            self.adopt(ch, addr, "controllo connessione")
            self.last_seen = time.monotonic()
            self.send_tunnel(frame(CONNSTATE_RES, bytes([ch, 0x00])), addr)

        elif svc == DISCONNECT_REQ:
            ch = body[0]
            self.send_tunnel(frame(DISCONNECT_RES, bytes([ch, 0x00])), addr)
            if ch == self.channel:
                log.info("La centrale ha chiuso il canale %s", ch)
                self.channel = None
                self.save_state()

        elif svc == DISCONNECT_RES:
            log.info("La centrale ha confermato la chiusura del canale")

        elif svc == TUNNEL_ACK:
            seq = body[2]
            fut = self.pending.get(seq)
            if fut and not fut.done():
                fut.set_result(body[3])

        elif svc == TUNNEL_REQ:
            ch, seq = body[1], body[2]
            cemi = bytearray(body[4:])
            self.adopt(ch, addr, "telegramma")
            self.last_seen = time.monotonic()
            self.send_tunnel(frame(TUNNEL_ACK, bytes([4, ch, seq, 0])), addr)
            if seq == self.rx_seq:
                return  # ripetizione già gestita
            self.rx_seq = seq
            if not cemi or cemi[0] != 0x11:  # solo L_Data.req
                return
            o = 2 + cemi[1]
            if cemi[o + 2:o + 4] == b"\x00\x00":
                cemi[o + 2:o + 4] = self.client_ia
            con = bytearray(cemi)
            con[0] = 0x2E  # L_Data.con verso la centrale
            asyncio.create_task(self.send_to_client(bytes(con), log_it=False))
            ind = bytearray(cemi)
            ind[0] = 0x29  # L_Data.ind verso HA
            self.remember(ind)
            self.send_routing(bytes(ind))
            if self.log_tg:
                log.info("Centrale -> HA   %s", describe(ind))

    async def send_to_client(self, cemi, log_it=True):
        async with self.send_lock:
            if self.channel is None or self.client is None:
                if log_it:
                    log.warning("Centrale non collegata, telegramma perso: %s", describe(cemi))
                return False
            loop = asyncio.get_running_loop()
            seq = self.tx_seq
            pkt = frame(TUNNEL_REQ, bytes([4, self.channel, seq, 0]) + cemi)
            for _ in range(2):
                fut = loop.create_future()
                self.pending[seq] = fut
                self.send_tunnel(pkt, self.client)
                try:
                    await asyncio.wait_for(fut, 1.0)
                    self.tx_seq = (seq + 1) % 256
                    self.save_state()
                    if log_it and self.log_tg:
                        log.info("HA -> Centrale   %s", describe(cemi))
                    return True
                except asyncio.TimeoutError:
                    pass
                finally:
                    self.pending.pop(seq, None)
            log.warning("Nessuna conferma dalla centrale (seq %s): chiedo un nuovo collegamento", seq)
            self.tx_seq = (seq + 1) % 256
            self.send_tunnel(frame(DISCONNECT_REQ, bytes([self.channel, 0]) +
                                   hpai(self.local_ip, self.port)), self.client)
            self.channel = None
            self.save_state()
            return False

    # ---------------- lato Home Assistant (routing)
    def send_routing(self, cemi):
        pkt = frame(ROUTING_IND, cemi)
        now = time.monotonic()
        self.echo = [(p, t) for p, t in self.echo if now - t < 3] + [(pkt, now)]
        self.routing.sendto(pkt, (MCAST_GRP, MCAST_PORT))

    def on_routing(self, data, addr):
        if len(data) < 6 or data[0] != 6 or data[1] != 0x10:
            return
        if struct.unpack("!H", data[2:4])[0] != ROUTING_IND:
            return
        now = time.monotonic()
        for i, (p, t) in enumerate(self.echo):
            if p == data and now - t < 3:
                del self.echo[i]
                return  # eco di un nostro invio
        cemi = data[6:]
        if not cemi or cemi[0] != 0x29:
            return
        o = 2 + cemi[1]
        if not cemi[o + 1] & 0x80:
            return  # solo telegrammi di gruppo
        dst = cemi[o + 4:o + 6]
        apci = ((cemi[o + 7] & 0x03) << 8) | cemi[o + 8]
        if apci & 0x3C0 == 0x000:  # GroupValueRead
            if not self.answer_read(dst):
                self.missing.add(ga_str(dst))
                if not self.missing_task:
                    self.missing_task = asyncio.get_running_loop().call_later(5, self.report_missing)
            return  # la centrale non risponde alle letture: non la disturbiamo
        if self.status_ga and dst == self.status_ga:
            return
        asyncio.create_task(self.send_to_client(bytes(cemi)))

    # ---------------- stato del collegamento
    def publish_status(self, value):
        if not self.status_ga:
            return
        cemi = bytes([0x29, 0x00, 0xBC, 0xE0]) + self.bridge_ia + self.status_ga + \
            bytes([0x01, 0x00, 0x80 | (1 if value else 0)])
        self.send_routing(cemi)
        self.published = value

    async def watchdog(self):
        last_report = 0.0
        while True:
            await asyncio.sleep(10)
            conn = self.connected
            now = time.monotonic()
            if conn != self.published or now - last_report > 60:
                if conn != self.published:
                    if conn:
                        log.info("Centrale COLLEGATA")
                    else:
                        if self.last_seen:
                            log.warning("Centrale SCOLLEGATA (nessun segnale da %s s)",
                                        int(now - self.last_seen))
                        else:
                            log.info("In attesa della centrale...")
                self.publish_status(conn)
                last_report = now


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    bridge = Bridge(load_options())
    await bridge.start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
