#!/data/data/com.termux/files/usr/bin/bash
# ═══════════════════════════════════════════════════════════════
#  Sovereign Stack — Termux Setup & Runner
#  Run this once:  bash termux_setup.sh
#  Then daily:     bash termux_setup.sh run
# ═══════════════════════════════════════════════════════════════

set -e
BOLD="\033[1m"
GREEN="\033[32m"
AMBER="\033[33m"
CYAN="\033[36m"
RESET="\033[0m"

banner() {
  echo -e "${GREEN}"
  echo "  ╔══════════════════════════════════════════╗"
  echo "  ║     ⚡ SOVEREIGN STACK — TERMUX          ║"
  echo "  ║     Zero-Cost Farm Intelligence          ║"
  echo "  ╚══════════════════════════════════════════╝"
  echo -e "${RESET}"
}

# ── Just run the server (skip setup) ────────────────────────────
if [ "$1" = "run" ]; then
  banner
  echo -e "${CYAN}Starting server on http://localhost:5000${RESET}"
  echo -e "${AMBER}Open this URL in your phone browser${RESET}"
  echo ""
  cd "$(dirname "$0")"
  python server.py
  exit 0
fi

# ── Full setup ───────────────────────────────────────────────────
banner
echo -e "${BOLD}Step 1/4 — Updating Termux packages${RESET}"
pkg update -y -q
pkg upgrade -y -q

echo -e "${BOLD}Step 2/4 — Installing system packages${RESET}"
pkg install -y python python-pip clang libffi openssl libjpeg-turbo 2>/dev/null || true
# Optional but nice:
pkg install -y termux-api 2>/dev/null || true   # for GPS coordinates

echo -e "${BOLD}Step 3/4 — Installing Python packages${RESET}"
pip install --upgrade pip -q

# Core packages (always install)
pip install flask requests numpy -q
echo -e "  ${GREEN}✓ flask, requests, numpy${RESET}"

# pandas + lxml (for Agmarknet scraper — may take a few minutes)
pip install pandas lxml -q && echo -e "  ${GREEN}✓ pandas, lxml${RESET}" || \
  echo -e "  ${AMBER}⚠ pandas/lxml skipped (market scraper will use mock data)${RESET}"

# Geospatial (optional, heavy — skip on low-RAM devices)
if [ "$(free -m | awk '/^Mem:/{print $2}')" -gt "1500" ]; then
  pip install shapely -q && echo -e "  ${GREEN}✓ shapely${RESET}" || true
else
  echo -e "  ${AMBER}⚠ shapely skipped (< 1.5 GB RAM — using built-in geometry)${RESET}"
fi

echo -e "${BOLD}Step 4/4 — Verifying setup${RESET}"
python -c "
import flask, requests, numpy
print('  ✓ All core packages OK')
print(f'  Flask {flask.__version__} | numpy {numpy.__version__}')
try:
    import pandas; print(f'  ✓ pandas {pandas.__version__}')
except: print('  ⚠ pandas not installed (market data will use mock prices)')
"

echo ""
echo -e "${GREEN}════════════════════════════════════════════${RESET}"
echo -e "${BOLD}  Setup complete! To start the server:${RESET}"
echo ""
echo -e "  ${CYAN}bash termux_setup.sh run${RESET}"
echo ""
echo -e "  Then open in browser:  ${AMBER}http://localhost:5000${RESET}"
echo ""
echo -e "  To access from other devices on same WiFi:"
TERMUX_IP=$(ip route get 1.1.1.1 2>/dev/null | grep -oP 'src \K\S+' || echo "YOUR_PHONE_IP")
echo -e "  ${AMBER}http://${TERMUX_IP}:5000${RESET}"
echo -e "${GREEN}════════════════════════════════════════════${RESET}"
