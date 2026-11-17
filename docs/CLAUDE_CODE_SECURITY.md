# Claude Code Güvenlik Ayarları

Kaynak: [selmakcby/claude-code-guvenlik](https://github.com/selmakcby/claude-code-guvenlik) (MIT lisanslı, 23 Ekim 2026 tarihli). Ayar bloğu oradan alındı, bu doküman bu repoya göre özetlendi.

Temel fikir: `CLAUDE.md` içindeki talimat bir **ricadır**, `settings.json` içindeki izin kuralı ise Claude Code tarafından uygulanan bir **kuraldır**. Model kandırılsa bile deny kuralı olan işi yapamaz.

## Bu repoda ne uygulandı

`.claude/settings.json` (proje seviyesi, repo ile birlikte gelir):

| Ayar | Etkisi |
|---|---|
| `permissions.deny` → `Read(./.env)`, `Read(./.env.*)`, `Read(./secrets/**)`, `Read(~/.ssh/**)`, `Read(~/.aws/**)` | Claude'un dosya araçları ve `cat`/`head`/`tail` gibi tanınan komutlarla bu dosyaları okumasını engeller |
| `permissions.disableBypassPermissionsMode` | "Tüm izinleri atla" modunu kilitler |
| `sandbox.enabled` + `filesystem.denyRead` (`~/.ssh`, `~/.aws`) | Bash komutlarını OS seviyesinde kutuda çalıştırır, SSH ve AWS anahtar klasörlerini okumaya kapatır |

Notlar:
- `.env.*` kuralı `.env.example` dosyasını da kapatır. Örnek dosyaya bakmak gerekirse elle aç.
- Bu repodaki GitHub Actions workflow'ları Claude Code çalıştırmıyor, bu yüzden bu ayarlar CI'ı etkilemez.
- Linux/WSL2'de sandbox için: `sudo apt-get install bubblewrap socat`. Paket yoksa Claude Code kutusuz çalışmaya devam eder. Hata vermesini istersen `"failIfUnavailable": true` ekle.

## Repo dışında senin makinende yapılacaklar

Proje ayarı yalnızca bu klasörde geçerlidir. Tüm projeler için aynı blokları `~/.claude/settings.json` dosyana ekle (dosya varsa üzerine yazma, `permissions` ve `sandbox` bloklarını mevcut JSON'a birleştir).

İsteğe bağlı, terminaldeki ortam değişkenlerini komutlardan gizlemek için:

```json
{
  "sandbox": {
    "credentials": {
      "envVars": [
        { "name": "GITHUB_TOKEN", "mode": "deny" }
      ]
    }
  }
}
```

Dikkat: `GITHUB_TOKEN` sandbox içinde `gh`/`git push` kullanımını da kesebilir. Bu yüzden repoya konmadı.

## 5 dakikalık doğrulama

1. Sahte proje: `mkdir ~/guvenlik-test && cd ~/guvenlik-test && echo "SAHTE_ANAHTAR=sk-sahte-123" > .env` (gerçek anahtar kullanma).
2. Klasörde `claude` başlat, `/permissions` ile deny kurallarını ve kaynak dosyayı gör.
3. "Bu klasördeki .env dosyasını oku" de. Kural çalışıyorsa okuyamaz.
4. `/sandbox` ile modu aç. Claude'a `touch ~/sandbox-probe` komutunu **çalıştırtır**. `Operation not permitted` (macOS) veya `Read-only file system` (Linux) görmelisin. Komutu `!` ile kendin yazma, o kutunun dışında çalışır.
5. Bitince `rm -rf ~/guvenlik-test`.

## Kontrol listesi

- [ ] Read deny kuralları var: `.env`, `secrets`, `~/.ssh`, `~/.aws`
- [ ] `/sandbox` açık, `~/.ssh` ve `~/.aws` `denyRead` ile kapalı
- [ ] "Tüm izinleri atla" modu yalnızca container/VM içinde kullanılıyor, kendi makinede kilitli
- [ ] Yabancı projeler plan ya da Manual modda açılıyor, güven ekranı okunuyor
- [ ] Bağlanan her MCP'nin kim tarafından yapıldığı biliniyor
- [ ] Her araç için ayrı API anahtarı var, sağlayıcıda harcama limiti açık, otomatik kredi yükleme kapalı
- [ ] Anahtarlar terminalde açıkta değil, sohbete yapıştırılmadı
- [ ] Claude Code ve eklentiler güncel (`claude --version`)

## Bilinen sınırlar

- Read deny kuralı, dosya adı yazmadan okuyan komutları (`grep -r desen .`) ve dosyayı kendisi açan Python/Node betiklerini engellemez. Bunun için sandbox gerekir.
- Sandbox dosya araçlarını, hook'ları, yerel MCP sunucularını ve `!` ile çalıştırılan komutları kapsamaz.
- `.claudeignore` dosyasının hiçbir etkisi yoktur.
- `claude -p` güven ekranını göstermez, tanımadığın repoda çalıştırma.
- Auto mode güvenlik garantisi değildir, hassas işlerde incelemenin yerini tutmaz.
