# TODO — AI projesini tamamla (eksik mühendislik maddeleri)

Çalışma dalı: `ai/claude/autonomous-sales-loop` (asla doğrudan `main`; bkz. AGENTS.md). Dal `main`'den sıfırlandı; PR #87 birleşti.
Kural: her adım küçük ve testli; bittiğinde anında `[x]` yapılır. Oturum kesilirse ilk açık maddeden devam edilir.

**Telegram'a dokunulmaz**: `company/telegram*.py`, `company/notifier.py` ve bildirim davranışı çalışıyor; değiştirme.
Sınırlar: onay kapıları, ödeme/webhook güvenliği, sırlar commit edilmez, bütçe $0, dış eylem (gönderme/yayın/harcama/silme) onaysız yapılmaz.
Kanıt kuralı: BACKLOG/ROADMAP kutusu yalnızca gerçek kod+test kanıtıyla işaretlenir; canlı doğrulama gereken madde "owner" olarak kalır.

## Faz A — Operatör: dead-letter inceleme ve güvenli yeniden oynatma
- [x] A1 `company/dead_letter.py`, `store.requeue_failed_task` ve scheduler yeniden deneme mantığını oku (telegram_ops'a dokunma)
- [x] A2 `company/ops.py`: `list_dead_letters` (redakte edilmiş, sır/PII yok) ve `replay_task` (yalnızca `approval_required=false`; onay gerektiren asla; denetim olayı yazar)
- [x] A3 API: `GET /api/ops/dead-letters`, `POST /api/ops/dead-letters/{task_id}/replay` (API anahtarı zorunlu)
- [x] A4 Testler: onaylı-kapılı görev yeniden oynatılamaz; çift oynatma yok; çıktı redakte; anahtarsız erişim yok

## Faz B — Yedekleme ve geri yükleme provası
- [x] B1 `company/backup.py`: görev/CRM/ürün/ödeme tablolarını JSONL + `manifest.json` (SHA-256, satır sayısı) olarak dışa aktar; sır sütunları asla yazılmaz
- [x] B2 `verify`: manifest hash + satır sayısı + gerekli anahtar kontrolü; kurcalamayı yakalar
- [x] B3 CLI `backup-export` / `backup-verify`; `docs/BACKUP_RESTORE.md` (owner'ın uygulayacağı prova adımları)
- [x] B4 Testler: round-trip, bozuk dosya, eksik tablo, sır sütunu sızmaz

## Faz C — Sağlayıcı maliyet/token telemetrisi ve bütçe kesici
- [ ] C1 `company/llm.py` çağrı ve kullanım (usage) yollarını oku
- [ ] C2 Çağrı başına token kullanımını (sağlayıcı, model, token sayısı; metin yok) olay olarak kaydet
- [ ] C3 `AI_COMPANY_MONTHLY_TOKEN_BUDGET` (0=kapalı): aşımda yeni LLM çağrısı reddedilir, görev "budget_exceeded" ile başarısız olur ve otomatik yeniden denenmez
- [ ] C4 CEO raporuna aylık token kullanımı satırı (veri yoksa "yok", 0 değil)
- [ ] C5 Testler

## Faz D — CRM operatör akışı
- [ ] D1 İletişim eklerken `legal_basis` doğrulaması/varsayılanı incele (`POST /api/crm/companies/{id}/contacts`)
- [ ] D2 `web/crm.html`: teklif listesinde "gönderim onayı iste" (request-send) düğmesi + durum; gönderim kapalıysa nedenini göster
- [ ] D3 Testler (uç nokta davranışı; HTML'de düğme)

## Faz E — Kapanış
- [ ] E1 `docs/FACTORY_COMPLETION_BACKLOG.md` ve `docs/ROADMAP.md`: yalnızca kanıtlı maddeleri işaretle, açıklamaları güncelle
- [ ] E2 `docs/OWNER_ACTIONS.md` güncelle (yeni bayraklar: bütçe, yedek)
- [ ] E3 Tüm testler yeşil, `compileall`, sır taraması
- [ ] E4 PR aç (dosyalar, test sonucu, riskler, gereken onaylar)
- [ ] E5 Yalnızca otonom yapılabilen tüm maddeler bitince `.gorev_tamamlandi` oluştur

## Owner'a ait (otomatik yapılamaz — kodlanmaz, kanıt gerektirir)
BMC canlı ürün/webhook/ödeme/iade testi, ürün yayın onayı, destek posta kutusu, hukuki sayfalar, KVKK/ETK incelemesi,
ürün lisans/yenileme yaşam döngüsü (canlı BMC verisi gerekir). Ayrıntı: `docs/OWNER_ACTIONS.md`.
