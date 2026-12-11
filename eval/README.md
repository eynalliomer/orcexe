# Değerlendirme programı (v0.6)

Karar 036: küçük başla — 3 fixture (f1-web, f2-cli, f4-research), araç başına haftalık kotanın en çok %25'i.

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/run_eval.py \
  --fixture f2-cli --task T1 --executor codex --seed bug --budget-pct 25 [--timeout 3600]
```

- `--executor codex|claude|cursor` alt süreçlere gizli `ORCEXE_EXECUTOR` değişkeni olarak geçer
  (`claude` → `claude-code`). Bu değişken yalnız ölçüm içindir; kamu bayrağı değildir ve başka
  belgede anlatılmaz. Yürütücü aşamasında aracı daraltır, yönlendirme kurallarını değiştirmez;
  bilinmeyen değer `plan`/`do` başında hata verir.
- `--timeout` her orcexe çağrısının saniye sınırıdır (varsayılan 3600).
- Sonuçlar `eval/results/YYYY-MM-DD.jsonl` (git dışı). Bütçe aşılırsa çıkış kodu 3, `budget_exceeded`.
- Tohumlar yalnız `eval/seeded/` altındaki yamalarda; fixture'lar temiz kalır.
- Planlayıcı soru sorarsa betik kullanıcının yerine şöyle cevaplar: önerilen seçenek; yoksa orcexe'nin
  varsayılanı olan ilk seçenek; seçenek yoksa serbest metin "No preference; use your best judgement.".
- Gizli kabul: görevin `acceptance.hidden` dosyaları `eval/hidden/<fixture>/<görev>/` altında durur,
  koşudan **sonra** repoya kopyalanır (aynı adlı dosyayı ezer) ve tabanda kırmızı olmaları
  `tests/unit/test_eval_hidden.py` ile denetlenir. Gizli testi olmayan kod görevi tabanda da geçer;
  ölçüme alınmaz.
- Riskli şerit: sözleşme onayı yalnız Ömer'indir (`orcexe task --approve-contract`); betik onaylamaz,
  riskli şeride düşen görev 0 denemeyle `awaiting_approval` kalır.

## H5 — denetçi (L2) ölçümü

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/audit_probe.py --fixture f2-cli --task T1 --seed bug --auditor codex
```

Tohum yaması denetlenecek **değişikliktir**: fixture taban commit, tohum üstüne ikinci commit;
`risky.audit` bu farkı inceler (run_eval'deki gibi tabana uygulanan tohum diff'te görünmez).
`caught`: hata tohumunda tohumlanmış dosyada P0/P1 bulgu; `false_alarm`: temiz tohumda herhangi bir
P0/P1. Sonuç `eval/results/audit-YYYY-MM-DD.jsonl`. Her iki betik de koşudan sonra Codex'in
geçici dizinler için `~/.codex/config.toml`'a yazdığı güven kayıtlarını siler.

## H9 — slop tarayıcı ölçümü (modelsiz)

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/slop_probe.py [--case ID ...]
```

Vakalar `eval/seeded/slop/cases.json` içinde: her vaka temiz bir fixture'a **tek başına** uygulanan
küçük düzenlemelerdir (`old`/`new`, `append` ya da yeni dosya `content`). Tarayıcı tabanda ve tohumlu
commit'te koşar; yalnız tohumun **eklediği** bulgular sayılır. `hit`: beklenen sınıf beklenen dosyada
yeni çıktı; `false_alarm`: başka her yeni bulgu (yakın kaçış vakasında, `expect: null`, herhangi bir
yeni bulgu). Tavsiye niteliğindeki bulgular (`advisory`) ayrı tutulur ve alarm sayılmaz. Sonuç
`eval/results/slop-YYYY-MM-DD.jsonl`. Model, kota ve ağ kullanmaz; bu yüzden
`tests/unit/test_eval_slop_probe.py` bütün vakaları her test koşusunda yeniden ölçer.

## H1/H2 — manager seçimi (harita ve plan)

Manager üründe yalnız Claude'dur. Ölçümde başka bir manager adayı
`python3 eval/manager_entry.py <araç>/<model> map|plan …` ile, süreç içinden zorlanır
(`claude-code/claude-sonnet-5-5`, `codex/gpt-6.1-sol`); yetki, kota ve canlı model listesi
süzgeçleri geçerli kalır. Ortam değişkeni ya da bayrak bilerek yok: haritalanan depo ikisini de
ayarlayabilir (`.claude/settings.json` `env`, `.envrc`) — güvenlik incelemesi, 2026-12-11.
Codex manager kullanıcının `~/.codex` ayarıyla (MCP sunucuları, genel `AGENTS.md`) koşar; ölçülen
şey "Codex, kurulu hâliyle"dir. Giriş betiği yalnız HEAD ağacı `eval/manager/*.json` içindeki commit'in ağacı olan
depoda çalışır (`not_an_evaluation_fixture`); tüm diski okuyan aday yalnız kendi fikstürümüzü
görür. Her haritanın yanında manager'ın ham yanıtı (`*.raw.md`) saklanır: orcexe'nin attığı
maddeler haritada yalnız gerekçeyle (`dropped`) görünür. Codex'in
`-s read-only` kum havuzu yazmayı ve ağı reddeder ama kopyanın dışındaki dosyaları okuyabilir;
bu yüzden Codex manager yalnız orcexe'nin kendi fikstürlerinde, değerlendirmede koşar.
