#!/usr/bin/env bash
# Yerel yedek döngü (bilgisayar açıkken). Limit/hata olursa 15 dk bekleyip TODO.md'den devam eder.
# Kullanım:  ./auto_loop.sh        (durdurmak için Ctrl+C veya .gorev_tamamlandi oluşturmak)
# Not: --dangerously-skip-permissions yalnızca güvendiğiniz bu depo klasöründe kullanın.
set -u
cd "$(dirname "$0")"

WAIT_SECONDS="${WAIT_SECONDS:-900}"   # 15 dakika
LOG_FILE="${LOG_FILE:-auto_loop.log}"
FIRST=1

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG_FILE"; }

command -v claude >/dev/null 2>&1 || { log "claude CLI bulunamadı (npm i -g @anthropic-ai/claude-code)"; exit 1; }

while true; do
  if [ -f .gorev_tamamlandi ]; then
    log "Görev tamamlandı (.gorev_tamamlandi var). Çıkılıyor."
    exit 0
  fi

  log "Claude çalışıyor (TODO.md'den devam)..."
  # İlk turda önceki oturum varsa -c ile sürdür; yoksa yeni oturum aç.
  if claude -c -p "TODO.md dosyasından devam et" --dangerously-skip-permissions >>"$LOG_FILE" 2>&1; then
    rc=0
  else
    rc=$?
    if [ "$FIRST" = "1" ]; then
      log "claude -c başarısız (rc=$rc); yeni oturumla deneniyor."
      claude -p "CLAUDE.md ve TODO.md dosyalarını oku, kaldığın yerden devam et. Bittiğinde .gorev_tamamlandi dosyasını oluştur." \
        --dangerously-skip-permissions >>"$LOG_FILE" 2>&1 && rc=0 || rc=$?
    fi
  fi
  FIRST=0

  if [ -f .gorev_tamamlandi ]; then
    log "Görev tamamlandı."
    exit 0
  fi

  log "Oturum bitti (rc=$rc). Limit/hata olabilir; $((WAIT_SECONDS/60)) dk bekleniyor."
  sleep "$WAIT_SECONDS"
done
