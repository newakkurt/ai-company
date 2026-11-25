# TODO — Otonom satış sistemi (ai-company)

Çalışma dalı: `ai/claude/autonomous-sales-loop` (asla doğrudan `main`; bkz. AGENTS.md).
Kural: her adım küçük, test edilebilir; bittiğinde anında `[x]` yapılır. Oturum kesilirse ilk `[ ]` maddeden devam edilir.

Ana hedef: Ajanların (14 rol) sürekli çalışıp talep araştırdığı, ürün/site ürettiği, aday firmaları değerlendirdiği,
onaylı müşteri iletişimi ve ödeme/teslimat hattıyla **kendi kendine satış yapan** bir sistem; Telegram'a yalnızca
satış tamamlandığında "hesabınızı kontrol edin" bildirimi gelsin.

Sınırlar (değişmez): onay kapıları, ödeme/webhook güvenliği, KVKK/ETK, bütçe $0, sırlar commit edilmez.
Toplu/izinsiz dış iletişim kapalı kalır; gönderim yalnızca insan onaylı, tek tek, suppression listesine uyarak yapılır.

## Faz 0 — Altyapı
- [x] 0.1 TODO.md oluştur
- [x] 0.2 CLAUDE.md'ye kalıcı devam kuralını ekle (mevcut içeriği koru)
- [x] 0.3 `.github/workflows/auto-claude.yml` (2 saatte bir + manuel; çalışma dalına push, main'e değil)
- [x] 0.4 `auto_loop.sh` ve `auto_loop.ps1` (limitte 15 dk bekle, `claude -c -p` ile devam)
- [x] 0.5 Workflow YAML + `auto_loop.sh` sözdizimi doğrulandı (`auto_loop.ps1` bu ortamda pwsh olmadığından çalıştırılarak doğrulanamadı)

## Faz 1 — Taban
- [x] 1.1 Saat-bağımlı testi düzelt: `test_autonomy.test_quota_failure_waits_24_hours_without_groq_fallback` (sabit tarih vs gerçek saat); tüm testler yeşil
- [x] 1.2 `python -m compileall -q company app.py` temiz

## Faz 2 — Telegram: yalnızca satış bildirimi
- [x] 2.1 `TELEGRAM_NOTIFY_MODE` (`all` varsayılan | `sales_only`) — notifier.py; satış, iptal/iade, beklenmeyen ödeme ve ONAY istekleri her modda iletilir; görev özeti/hata/rapor gürültüsü `sales_only`'de susar
- [x] 2.2 Satış mesajı metni: "Satış tamamlandı — hesabınızı kontrol edin" + dürüstlük notu (webhook ≠ banka); PII yok
- [x] 2.3 `ceo-report --send` ve sağlık raporu `sales_only` modunda gönderimi atlar (`--force` ile geçilir)
- [x] 2.4 Testler: modlar, onay isteği her modda geçer, satış mesajı içeriği, PII sızıntısı yok
- [x] 2.5 `.env.example` ve docs güncelle

## Faz 3 — Satış hunisi ve görünürlük
- [x] 3.1 Mevcut hunisini incele (crm.py, ceo_report.py, web/sales.html) ve boşlukları listele
- [x] 3.2 Salt-okunur huni sorgusu: aday → doğrulandı → taslak → onaylandı → gönderildi → yanıt → checkout → ödeme webhook'u → payout → banka (ayrı aşamalar; veri yoksa "unavailable", 0 değil)
- [x] 3.3 `/api/sales/funnel` uç noktası (kimlik doğrulamalı) + test
- [x] 3.4 Huni paneli iç `web/crm.html`'de (`sales.html` herkese açık pazarlama sayfası; iç veri konmaz)

## Faz 4 — Onaylı müşteri iletişimi hattı
- [x] 4.1 Mevcut gönderim yolunu incele (mailbox.py, approvals.py, delivery.py)
- [x] 4.2 Taslak teklif → tek kapsamlı `outreach.send` onayı → gönderim; suppression/opt-out kontrolü; günlük limit kalıcı
- [x] 4.3 Gelen yanıt zaten `record_mail` ile CRM'e yazılıyor ve hunide 'Gelen yanıt' olarak sayılıyor; cevaplar mevcut draft modunda (yeni aşama eklenmedi: `crm_companies` aşama kümesi sabit)
- [x] 4.4 (mevcut, testli: `test_inbound_unsubscribe_creates_suppression`) Opt-out ("durdur/unsubscribe") algıla → suppression
- [x] 4.5 Testler: onaysız gönderim imkânsız, suppression'lı adrese gönderim yok, çift gönderim yok

## Faz 5 — Ödeme → teslimat → bildirim
- [ ] 5.1 İmzalı test webhook'uyla uçtan uca akışı doğrula (ledger 1, entitlement 1, e-posta/teslim bağlantısı, bildirim 1)
- [ ] 5.2 Tekrarlanan webhook idempotent; iade entitlement'ı iptal eder (test)
- [ ] 5.3 Gelir paneli: brüt / ücret / iade / abonelik / doğrulanmış banka mutabakatı ayrı

## Faz 6 — Ajan sürekliliği
- [ ] 6.1 Zamanlayıcı: 14 rolün her gün/hafta dönüşümlü çalıştığını doğrulayan test + ajan başına son çıktı zamanı raporu
- [ ] 6.2 Kota/dead-letter için güvenli, sınırlı yeniden deneme (onay gerektirenler asla otomatik)

## Faz 7 — Owner'a ait girdiler (otomatik yapılamaz — `docs/OWNER_ACTIONS.md`)
- [ ] 7.1 `docs/OWNER_ACTIONS.md`: BMC webhook secret + ürün eşleme, SMTP, publish onayı, hukuki sayfalar, Telegram sohbet kimliği, GitHub secret'ları (`CLAUDE_CODE_OAUTH_TOKEN`), Actions'ta PR oluşturma izni, PR birleştirme sırası
- [ ] 7.2 `/readyz` ve CEO raporunda eksik girdiler açıkça "yapılandırılmadı" görünür

## Faz 8 — Kapanış
- [ ] 8.1 Tüm testler (`python -m unittest discover -s tests`) yeşil
- [ ] 8.2 Sır taraması (commit edilen dosyalarda anahtar/token yok)
- [ ] 8.3 PR açıklaması: dosyalar, test komutu/sonucu, riskler, gereken onaylar (AGENTS.md madde 9)
- [ ] 8.4 Yalnızca otonom yapılabilen tüm maddeler bitince ve testler doğrulanınca `.gorev_tamamlandi` oluştur (Faz 7 maddeleri owner'a devredilmiş sayılır)
