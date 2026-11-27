#!/bin/zsh
# По расписанию создаём проверенный снимок на Work. При подключении Distrib
# пробуем передать готовый архив и проверить его повторным чтением.
set -u
BASE="/Volumes/Work/Users/geg/Мои проекты/Ai Projects"
LOG="$BASE/claude-memory-compiler/scripts/backup-external.log"
log() { print -r -- "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG" }

notify() {
  local env_file="$BASE/Hybrid System/scripts/.env" token chat
  [[ -f "$env_file" ]] || return 0
  token=$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$env_file" | cut -d= -f2- | tr -d '"' | tr -d "'")
  chat=$(grep -m1 '^TELEGRAM_AUDIT_CHAT_ID=' "$env_file" | cut -d= -f2- | tr -d '"' | tr -d "'")
  [[ -n "$token" && -n "$chat" ]] || return 0
  local resp
  resp=$(curl -s -m 15 "https://api.telegram.org/bot$token/sendMessage" \
              --data-urlencode "chat_id=$chat" --data-urlencode "text=$1")
  # Отчёт о бэкапе, не доехавший в Telegram, — тот же молчаливый пропуск.
  if [[ "$resp" == *'"ok":true'* ]]; then log "Telegram sent: True"
  else log "Telegram sent: False — ${resp:0:120}"; fi
}

report=$(/usr/bin/python3 -B "${0:A:h}/hybrid_snapshot.py" "$@" 2>>"$LOG")
rc=$?
if (( rc != 0 )) && [[ -z "$report" ]]; then
  report="🔴 Задание бэкапа завершилось с кодом $rc. Подробности в backup-external.log."
fi
if [[ -n "$report" ]]; then
  log "$report"
  notify "$report"
fi
exit "$rc"
