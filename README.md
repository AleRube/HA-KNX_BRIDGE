# HA-KNX_BRIDGE

Repository di add-on per Home Assistant.

## INIM KNX Bridge

Ponte KNXnet/IP tra una centrale antintrusione **INIM Prime** con scheda **PrimeLAN**
e **Home Assistant**, senza gateway KNX fisico e senza knxd.

```
Centrale INIM (PrimeLAN) --tunneling--> INIM KNX Bridge --routing (multicast)--> Home Assistant (integrazione KNX)
```

- La centrale si collega al ponte come a un gateway KNX/IP (tunneling UDP).
- I telegrammi della centrale arrivano a Home Assistant in KNX Routing (224.0.23.12:3671), e i comandi di HA arrivano alla centrale.
- Se il ponte si riavvia, **riprende il collegamento della centrale** senza che questa debba ricollegarsi.
- Pubblica su un indirizzo di gruppo (default `15/7/255`) lo stato di collegamento della centrale: 1 = collegata, 0 = scollegata.
- **Memoria degli stati**: risponde alle letture di Home Assistant con l'ultimo valore ricevuto dalla centrale (che non risponde alle letture). Con `sync_state: init` le entità hanno lo stato corretto subito dopo l'avvio di HA.
- **SYNC automatico**: dopo un riavvio del ponte chiede alla centrale di rimandare tutti gli stati (richiede il SYNC abilitato in Prime/STUDIO).
- Log leggibile di ogni telegramma.

### Installazione

1. In Home Assistant: **Impostazioni → Componenti aggiuntivi → Store → ⋮ → Repository**, aggiungi
   `https://github.com/AleRube/HA-KNX_BRIDGE`
2. Installa **INIM KNX Bridge** e avvialo.
3. Integrazione **KNX** di Home Assistant: tipo di connessione **Routing** (multicast `224.0.23.12`, porta `3671`). **Non usare Tunneling**: il tunnel del ponte è riservato alla centrale.
4. In **Prime/STUDIO → Programmazione KNX**:
   - Indirizzo IP del gateway KNX: IP di Home Assistant
   - Porta UDP del gateway KNX: `3671` (opzione `tunnel_port`)
   - Indirizzo fisico del gateway KNX: un indirizzo libero (es. `1.1.200`). **La centrale lo usa come mittente dei propri telegrammi**: non usare l'indirizzo del ponte né quelli di altri dispositivi.
   - Il codice utente selezionato come "Codice di centrale" deve avere un **PIN** e i permessi su aree e uscite da comandare.
   - Abilitazione funzionalità SYNC: indirizzo `0/7/255` (opzione `sync_ga`).

### Opzioni

| Opzione | Default | Descrizione |
|---|---|---|
| `tunnel_port` | `3671` | Porta UDP su cui si collega la centrale |
| `client_address` | `1.1.251` | Indirizzo assegnato alla connessione tunnel |
| `bridge_address` | `1.1.249` | Indirizzo usato dal ponte per pubblicare lo stato |
| `status_ga` | `15/7/255` | Indirizzo di gruppo dello stato di collegamento (vuoto = disattivato) |
| `local_ip` | vuoto | IP di Home Assistant (vuoto = automatico) |
| `panel_ip` | vuoto | IP della centrale: se impostato, solo lei può collegarsi al tunnel |
| `sync_ga` | `0/7/255` | Indirizzo SYNC della centrale: dopo un riavvio il ponte chiede tutti gli stati |
| `log_telegrams` | `true` | Scrive ogni telegramma nel log |

Esempio di sensore in Home Assistant:

```yaml
knx:
  binary_sensor:
    - name: "Centrale INIM collegata"
      state_address: "15/7/255"
      device_class: connectivity
      sync_state: init
```

### Avvertenze

- Progetto non ufficiale, non affiliato a INIM Electronics.
- Il tunneling e il routing KNX **non hanno autenticazione**: chiunque nella stessa rete può inviare comandi alla centrale. Usare solo in una LAN fidata, separata dalla rete ospiti.
- Usare a proprio rischio.
