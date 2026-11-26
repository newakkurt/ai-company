# Agent Operating Guide

Before acting:
1. Read ANAYASA.md (incl. "Agent Harness Kuralları"; code in company/harness/) and the relevant project entry.
2. Turn the request into a bounded objective with acceptance criteria.
3. Prefer inspection and plans before modifications.
4. Keep changes isolated to the requested repository.
5. Never expose secrets in output.

For every task:
- Create a task record.
- Identify owner agent and required inputs.
- Separate facts, assumptions, and recommendations.
- Run relevant tests.
- Return changed files, test results, risks, and required approval.

Do not publish, deploy, spend money, delete data, or modify real network devices without explicit approval for that exact action.

Multi-assistant rules: more than one AI assistant works in this repository and `main` auto-deploys. Read `AGENTS.md` (branch + PR, tests first, merge one at a time) before changing anything.

## Otonom devam kuralı (kalıcı)

Her oturum başlangıcında önce `TODO.md` dosyasını oku. Tamamlanan her adımı anında `[x]` olarak işaretle ve sıradaki adımı belirle. Eğer token veya süre limitine takılıp oturum kesilirse, sonraki oturumda sıfırdan başlama, doğrudan `TODO.md` dosyasındaki ilk `[ ]` işaretli maddeden devam et. Tüm maddeler eksiksiz bittiğinde ve testler doğrulandığında ana dizinde `.gorev_tamamlandi` adında boş bir dosya oluştur.

Bu kuralın bu depodaki sınırları (yukarıdaki kuralları geçersiz kılmaz):
- Çalışma dalı `ai/claude/autonomous-sales-loop`; `main`'e doğrudan push yok (AGENTS.md madde 1). Otomasyon yalnızca bu dala yazar.
- `TODO.md`'deki "Owner'a ait" bölümü (BMC sırları, SMTP, yayın onayı, hukuki sayfalar) otomatik yapılamaz; `docs/OWNER_ACTIONS.md`'de belgelenmesi yeterlidir. `.gorev_tamamlandi` için otonom yapılabilen tüm maddelerin bitmesi yeterlidir.
- Telegram (`company/telegram*.py`, `company/notifier.py`) çalışıyor; TODO.md açıkça istemedikçe değiştirilmez.
- Onay kapıları, ödeme/webhook güvenliği ve `company/harness/escalation.py` zayıflatılmaz; dış eylem (gönderme, yayın, harcama, silme) açık onay olmadan yapılmaz.
- Her commit öncesi `python -m unittest discover -s tests` yeşil olmalı. Sır commit edilmez.
