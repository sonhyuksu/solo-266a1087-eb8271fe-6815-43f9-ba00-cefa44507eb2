#!/usr/bin/env bash
# Executable API walk-through against a running volume service.
#
# Usage:
#   ./scripts/api_examples.sh            # uses http://localhost:8000
#   BASE_URL=http://127.0.0.1:8000 ./scripts/api_examples.sh
#
# Requirements: curl, python3 (for 4 KiB payload generation and pretty print).
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
check() { command -v "$1" >/dev/null 2>&1 || { echo "missing command: $1" >&2; exit 1; }; }
check curl
check python3

say "1) health"
curl -sS "$BASE_URL/health"; echo

say "1b) reset the demo area (free LBAs 0..20) so the script is re-runnable"
for lba in $(seq 0 20); do
  curl -sS -X DELETE "$BASE_URL/blocks/$lba" >/dev/null
done
echo "demo area cleared"

say "2) write three 4 KiB blocks at LBA 0,1,3 (LBA 3 is an all-zero block)"
python3 -c "open('$TMP/b1.bin','wb').write(bytes([0xAA])*4096)"
python3 -c "open('$TMP/b2.bin','wb').write(bytes([0xBB])*4096)"
python3 -c "open('$TMP/b0.bin','wb').write(bytes(4096))"
curl -sS -X PUT --data-binary "@$TMP/b1.bin" "$BASE_URL/blocks/0"; echo
curl -sS -X PUT --data-binary "@$TMP/b2.bin" "$BASE_URL/blocks/1"; echo
curl -sS -X PUT --data-binary "@$TMP/b0.bin" "$BASE_URL/blocks/3"; echo

say "3) read back block 0 (first 8 bytes shown)"
curl -sS "$BASE_URL/blocks/0" | head -c 8 | od -An -tx1

say "4) read a hole at LBA 2 -> HTTP 404"
curl -sS -o /dev/null -w "status=%{http_code}\n" "$BASE_URL/blocks/2"

say "5) query range [0,5): allocated blocks vs holes"
curl -sS "$BASE_URL/ranges?start=0&count=5" | python3 -m json.tool

say "6) OVERLAPPING MOVE: source [0..3] -> destination [2..5]"
curl -sS -X POST -H 'Content-Type: application/json' \
  -d '{"source":0,"destination":2,"count":4}' "$BASE_URL/blocks/move" | python3 -m json.tool

say "7) inspect destination range [2..5]: data, hole, all-zero block preserved"
curl -sS "$BASE_URL/ranges?start=2&count=4" | python3 -m json.tool
echo "block 2 first bytes (expect AA):"
curl -sS "$BASE_URL/blocks/2" | head -c 8 | od -An -tx1
echo "block 4 mirrors source LBA 2 which was a HOLE -> 404:"
curl -sS -o /dev/null -w "status=%{http_code}\n" "$BASE_URL/blocks/4"
echo "block 5 is the relocated all-zero block and stays ALLOCATED (all zeros):"
curl -sS -o /dev/null -w "status=%{http_code} (200=allocated)\n" "$BASE_URL/blocks/5"
curl -sS "$BASE_URL/blocks/5" | od -An -tx1 | head -2

say "8) source-only LBAs 0 and 1 must now be holes -> 404"
curl -sS -o /dev/null -w "LBA0 status=%{http_code}\n" "$BASE_URL/blocks/0"
curl -sS -o /dev/null -w "LBA1 status=%{http_code}\n" "$BASE_URL/blocks/1"

say "9) OCCUPIED DESTINATION: write block 20, then try moving [10..11] -> [19..20]"
curl -sS -X PUT --data-binary "@$TMP/b1.bin" "$BASE_URL/blocks/20" >/dev/null
curl -sS -X PUT --data-binary "@$TMP/b2.bin" "$BASE_URL/blocks/10" >/dev/null
curl -sS -w "\nstatus=%{http_code}\n" -X POST -H 'Content-Type: application/json' \
  -d '{"source":10,"destination":19,"count":2}' "$BASE_URL/blocks/move"

say "10) failed move changed nothing: LBA10 still holds BB, LBA20 still AA"
curl -sS "$BASE_URL/blocks/10" | head -c 1 | od -An -tx1
curl -sS "$BASE_URL/blocks/20" | head -c 1 | od -An -tx1

say "11) retry with destination LBAs 19,20 free after deleting LBA20 -> success"
curl -sS -X DELETE "$BASE_URL/blocks/20"; echo
curl -sS -X POST -H 'Content-Type: application/json' \
  -d '{"source":10,"destination":19,"count":2}' "$BASE_URL/blocks/move" | python3 -m json.tool

say "12) volume stats"
curl -sS "$BASE_URL/volume/stats" | python3 -m json.tool

say "done"
