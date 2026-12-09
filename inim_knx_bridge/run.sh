#!/usr/bin/with-contenv bashio
bashio::log.info "Avvio INIM KNX Bridge..."
exec python3 -u /bridge.py
