# INIM KNX Bridge

Fa da gateway KNXnet/IP (tunneling) per la centrale INIM con PrimeLAN e inoltra
i telegrammi a Home Assistant in KNX Routing (multicast 224.0.23.12:3671).
Sostituisce knxd.

Se il ponte si riavvia, riprende il collegamento della centrale senza che questa
debba ricollegarsi (canale e sequenza salvati in /data/state.json).

## Opzioni
- tunnel_port: porta UDP su cui la centrale si collega (in Prime/STUDIO: "Porta UDP del gateway KNX"). Default 3671 (la stessa di un gateway KNX standard).
- client_address: indirizzo assegnato alla centrale nella connessione (la INIM usa comunque quello impostato in Prime/STUDIO).
- bridge_address: indirizzo usato dal ponte per pubblicare lo stato.
- status_ga: indirizzo di gruppo su cui viene pubblicato 1 = centrale collegata, 0 = scollegata (ogni 60 s e a ogni cambio). Vuoto per disattivare.
- local_ip: IP di Home Assistant; vuoto = rilevamento automatico.
- log_telegrams: scrive nel log ogni telegramma.
- panel_ip: IP della centrale (facoltativo). Se impostato, solo quell'IP può collegarsi al tunnel. In ogni caso Home Assistant stesso non può collegarsi in Tunneling: l'integrazione KNX va configurata in Routing.
