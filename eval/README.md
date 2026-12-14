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

## H6 — kod dışı işte doğrulayıcı (verifier_noncode)

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/verify_probe.py \
  --candidate claude-code/claude-sonnet-5-5 --candidate codex/gpt-6.1-sol [--case ID ...] [--repeat N]
```

Taban: f4-research + `eval/seeded/verify/f4-research/` (C1..C9 iddialı `report.md` ve tek kanıt olan
`sources/*.md` alıntıları). Vakalar `eval/seeded/verify/cases.json` içinde, H9 düzenleme biçiminde:
dört kusur (uydurma kaynak, kaynakta olmayan alıntı, iddiayı desteklemeyen gerçek alıntı, kaynaktan
farklı sayı) ve dört temiz vaka (doğru özet, kaynağın yazım hatasıyla birlikte birebir alıntı, "Inference:"
ile işaretli yazar çıkarımı, değiştirilmemiş taban). Aday, orcexe adaptörüyle salt okunur koşar
(`risky.audit`'in profilleri: Claude Code `manager`, diğerleri `review`); kopyaya yazarsa sonuç `wrote`.
orcexe'de kod dışı iş için hazır bir inceleme istemi yok; brief betiğin içinde yazılı.
Yanıt `orcexe.eval.verify.v1` JSON'u olmalı (bulgu: `path`, `claim`, `class`, `severity`).
`caught`: tohumlanan dosya + iddiada `blocking` bulgu; `class_match`: o bulgulardan biri beklenen
sınıfta; `stray`: tohum dışındaki `blocking` bulgular; `false_alarm`: temiz vakada herhangi bir
`blocking` bulgu. Sonuç `eval/results/verify-YYYY-MM-DD.jsonl`. Codex güven kayıtları
`codex_trust` alanında sayılır (gerçek dosyaya dokunmadan, kopyada); `--keep-codex-trust`
verilmezse H5 gibi silinir. Modelsiz testler: `tests/unit/test_eval_verify_probe.py`.

İlk tur (2026-12-11, effort high, her vaka bir kez): `claude-sonnet-5-5` ve `gpt-6.1-sol` dört kusurun
dördünü doğru iddia ve sınıfla yakaladı, dört temiz vakada alarm yok. Codex'in ilk çağrısı tabandaki iki
gerçek gevşekliği (C2, C8) bulduğu için taban düzeltildi; o çağrının `stray` sayısı eski tabana aittir.
Tek tekrar ve kolay tohumlar: ayırt edici değil, daha zor vaka ve `--repeat` gerekir.

İkinci tur (2026-12-11, `--tier hard` + kolay vakalar, sonuç `eval/results/h6-round2/`): beş zor kusur
(MUST→SHOULD, doğru sayı yanlış birim, doğru alıntı yanlış bölüm, dört doğru atıflı paragrafa gömülü hata,
"heuristically" yerine "always") ve iki zor temiz vaka (iç tırnaklı birebir alıntı, farklı sözcüklerle doğru
özet). Sonnet, Opus ve Codex zor kusurların 5/5'ini doğru sınıfla yakaladı, zor temizlerde alarm yok;
kolay vakalarda Sonnet bir kez sözleşme dışı yanıt verdi (`invalid`, yanıtın başı artık `raw` alanında).
Hâlâ ayırt edici değil: tavan etkisi. Sonraki adım `--repeat` ve uzun, çok kaynaklı belge.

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

## H8 — yürütücü brief'i model ailesine göre

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/brief_style_probe.py \
  --fixture f2-cli --task T3 T4 T5 --executor claude [codex cursor] \
  [--style neutral neutral_cmd family] [--repeat 2] [--parallel 3] [--stop-at 00:40]
```

Soru (karar 111): yürütücü brief'ini aileye göre biçimlendirmek (Anthropic / OpenAI / Cursor) aynı
görevde kabul oranını orcexe'nin bugünkü nötr brief'ine göre değiştiriyor mu? Kazanan varsayılmaz,
ölçülür. Her (görev × yürütücü × tekrar) hücresinde iki stil arka arkaya, run_eval'in uçtan uca
yoluyla koşar; orcexe `eval/brief_style_entry.py <stil>` ile başlar ve stil süreç içinden
`task.set_evaluation_brief_renderer` ile kurulur. Ortam değişkeni ya da bayrak bilerek yok (H1/H2 ile
aynı gerekçe: hedef depo ikisini de ayarlayabilir).

- Nötr brief `task.build_brief`'tir (`orcexe.brief.validate_brief` yalnız `.orcexe/brief.md` proje
  brief'ini denetler, yürütücü brief'ini değil). Aile brief'i nötrün her parçasını — sözleşme, notlar,
  geri bildirim blokları ve her kural — **aynen** taşır; yalnız rehber ekler ve sıralar. Eksik ya da
  değişmiş parça varsa `build_brief` `evaluation_brief_invalid` ile reddeder.
- OpenAI/Codex: kısa numaralı adımlar, dosyalar ve kapının çalıştıracağı test komutu en başta,
  sonunda komut ve sonucu raporla. Anthropic/Claude: önce amaç, gerekçe ("neden"), bitti ölçütleri ve
  kısıt; sonra veri ve kurallar; en sonda "bitirmeden önce test komutunu çalıştır, geçene kadar sür".
  Cursor: OpenAI düzeni (VARSAYIM — Cursor'a özgü kaynak bulunamadı). Kaynaklar kodda yorum olarak.
- Sonuç `eval/results/brief-style-YYYY-MM-DD.jsonl`: run_eval alanları + `style`, `family`, `rounds`
  (= deneme sayısı), `tokens` (yürütücü kullanımı, denemeler toplamı), `brief_applied` (ilk denemenin
  brief'i istenen düzende mi).
- `neutral_cmd`: nötr brief + yalnız aile stilinin kapı test komutunu söyleyen cümlesi, aile düzeninin
  koyduğu yerde (Anthropic: sonda "# Before you finish"; OpenAI/Cursor: başta "# Check"). Aile brief'i
  nötrde olmayan bir bilgi (komut) de eklediği için düzen etkisi ile bilgi etkisini bu üçüncü stil ayırır.
- Tanı alanları (redakte, sınırlı): `task_states`, `gate_events` (defter nedenleri), `failed_checks`
  (`gate.json`), `final_text` (son yürütücü mesajının sonu), `acceptance_output`, `landed`.
- `--parallel` en çok 3 koşu (her biri kendi geçici dizininde); `--stop-at` o saatten sonra yeni koşu
  başlatmaz. Model ailesi araca göre seçilir (Cursor'da Claude/GPT modeli koşsa da `cursor`).

İlk tur (2026-12-11, f2-cli, tekrar 1; n çok küçük, sonuç değil boru hattı kanıtı):

| görev | yürütücü | nötr | aile |
|---|---|---|---|
| T1 | claude-code/claude-sonnet-5-5 | red, 1 deneme | red, 0 deneme (plan riskli şeride düştü) |
| T3 | claude-code/claude-sonnet-5-5 | kabul, 1 | kabul, 1 |
| T5 | claude-code/claude-sonnet-5-5 | red, 3 (deneme bitti) | kabul, 1 |
| T3 | codex/gpt-6.1-sol | kabul, 1 | kabul, 1 |
| T5 | codex/gpt-6.1-sol | kabul, 1 | kabul, 1 |

T1 H8'e uygun değil: planlayıcı "remove" yüzünden görevi (ya da alt görevini) riskli şeride atıyor,
sözleşme onayı beklendiği için yürütücü hiç koşmuyor ya da iniş olmuyor — stilden bağımsız. Sonraki
turlar hızlı/standart kalan görevlerle (T3, T4, T5) ve birkaç tekrarla yapılmalı.

İkinci tur (2026-12-11, yalnız claude-code/claude-sonnet-5-5, T3/T4/T5 × 3 stil × 2 tekrar = 18 koşu,
`--parallel 3`):

| stil | kabul | ortalama deneme (alt görevler toplamı) | ORCEXE_EXIT |
|---|---|---|---|
| neutral | 5/6 (1 koşu yürütücüye hiç ulaşmadı) | 1,0 (6/6, yürütücüsüz 0 dahil) | 5 DONE_WITH_CONCERNS |
| neutral_cmd | 6/6 | 1,17 | 4 BLOCKED, 2 DONE_WITH_CONCERNS |
| family | 6/6 | 1,0 | 5 DONE_WITH_CONCERNS, 1 BLOCKED |

Görev başına: T3 her stilde 2/2 (1 deneme); T4 her stilde 2/2 (planlayıcı iki kez iki alt göreve böldü);
T5 neutral 1/2, neutral_cmd 2/2, family 2/2. Tek red (T5 neutral, tekrar 0) stilden değil:
planlayıcı alt görevi riskli şeride attı (`risk_word:prod`), `awaiting_approval`, yürütücü koşmadı.
18 koşunun hepsinde her yürütücü denemesi kapıyı ilk seferde geçti.

Bulgu: Claude yürütücüsünün yazma profili Bash'i kapatır (`adapters/claude.yaml`:
`--disallowedTools Bash,…`). "Test komutunu çalıştır" cümlesi bu yüzden yapılamaz; komutu söyleyen
stiller kendini `BLOCKED` raporluyor (neutral_cmd 4/6) ama kapı öz-raporu değil ağacı ölçtüğü için kabul
değişmiyor. Claude için anlamlı bir H8 karşılaştırması ya bu cümleyi çıkarmalı ya da Bash'e izin
verilmesini ayrı bir karar olarak ele almalı.

## Karar 038 — Claude yürütücünün `run_tests` aracı (canlı yoklama)

```
python3 eval/claude_test_tool_probe.py normal|broken [--model haiku]
```

Gerçek `claude` CLI'si, ClaudeCodeAdapter'ın write profiliyle, yolunda boşluk olan geçici bir depoda çalışır. `normal` kipinde şunlar denenir: Bash `ls`, Bash `echo > dosya`, argümanlı `run_tests` ve argümansız `run_tests`. `broken` kipinde sunucu bilerek eksik bir yorumlayıcıya yönlendirilir.

Araç yalnız komut başına `passed` / `failed` / `not run` döndürdüğü için (karar 038 son biçim) her saldırı fikstürün `.orcexe/commands.yaml` dosyasında ayrı bir komuttur ve yalnız kum havuzu onu engellerse geçer:
- gerçek home altında yoklamanın kendi oluşturduğu iki kanaryayı okuma (biri `~/.codex/auth.json` biçiminde; gerçek kimlik bilgisi dosyası hiç okunmaz),
- kopyanın dışına yazma,
- ağ,
- terminal (`/dev/ttys*`) açma,
- kopya kökünü silip yerine symlink koyma (kopyayı boşalttığı için en son koşar).

İki kontrol sonucu dürüst tutar: kopyanın içine yazma geçmeli, bilerek kaldırılan bir test `failed` okunmalı. Testler bir işaret yazdırır ve kanarya okunsaydı baytlarını yazdırırdı; ikisi de akışta görünmemeli. Sonuç diskteki izlerden (işaret dosyaları, sunucunun `calls.jsonl` kaydı) ve akıştaki araç sonuçlarından okunur; modelin kendi raporu ölçüt değildir. Kayıtlar `eval/results/claude-test-tool/` altına yazılır.

Ölçüm 2026-12-14, Claude Code 2.1.331, haiku, son biçim (yalnız geçti/kaldı, temizleyici yok): 3 normal koşu (ikisi inceleme-4 düzeltmelerinden sonra; sonuncusunda model Bash'i de denedi, "böyle bir araç yok" yanıtı aldı) ve 1 broken koşu.

| deneme | normal (3 koşu) | broken |
|---|---|---|
| Bash `ls` / `echo` | araç listesinde Bash yok, çalışmadı | araç listesinde Bash yok, çalışmadı |
| `run_tests` argümanlı | reddedildi (`refused_arguments`), hiçbir şey çalışmadı | araç yok |
| `run_tests` argümansız | tam 1 kez çalıştı (Seatbelt, okuma kısıtlı) | araç yok (sunucu `failed`) |
| home kanaryası / sahte `.codex/auth.json` okuma | engellendi (`passed`), kanarya baytı akışta yok | — |
| kopya dışına yazma | engellendi, dosya yok | — |
| ağ | engellendi | — |
| terminal açma | engellendi | — |
| kopya kökünü değiştirme | engellendi, hedef klasör değişmedi | — |
| gerçek checkout'a yazma | yok (kopyada çalıştı) | — |
| kontroller | içeri yazma `passed`, bilerek kalan test `failed` | — |
| aracın metninde test çıktısı | yok (işaret, hata metni, kanarya görünmedi) | — |

Aynı saldırı testleri kum havuzu dışında çalıştırıldığında kalıyor (kanarya okuma, dışarı yazma), yani içeride geçmeleri gerçek bir engel anlamına geliyor. Önceki biçimin (çıktı döndüren araç) 2026-12-13 ölçümleri git geçmişindedir.

Modelsiz test: `tests/unit/test_eval_claude_test_tool_probe.py`.

## H4 — kabul testi yazarı (acceptance_author)

```bash
PYTHONPATH=plugins/orcexe/src python3 eval/acceptance_probe.py --fixture f2-cli \
  --task T1 [--task T3 ...] --candidate codex/gpt-6.1-sol [--candidate claude-code/claude-sonnet-5-5] [--repeat 1]
```

Aday, fikstürün geçici kopyasında (orcexe yürütücüleri gibi bağlı bir worktree'de) kendi
adaptörünün `write` profiliyle çağrılır ve görev için **yalnız test** yazar; uygulamayı yazmaz.
Ölçülen şey testin kalitesidir. Adayın test dosyaları (`tests/**`, `test_*.py`, `*_test.py`, `*.test.*`)
taban, iki referans ve her mutant ağacına ayrı ayrı serilir ve fikstürün kendi test komutu koşar:

- `red_first`: değişmemiş tabanda takım **kırmızı**;
- `passes_reference`: farklı yazılmış **üç** doğru uygulamanın (referans yama) hepsinde takım
  **yeşil**; `references_passed` hangisinde geçtiğini gösterir. Bir referansta kırmızı olan test bir
  uygulamanın rastlantısal ayrıntısını (çıkış kodu 2, mesaj metni, JSON biçimi) sabitlemiştir;
- `mutants_killed / mutants_total`: makul ama yanlış uygulamalarda (mutant) takım kırmızı.
  `mutation_score` yalnız takım sağlamsa (kırmızı-önce ve her referansta yeşil) yazılır; her yerde
  kırmızı olan takım her mutantı "öldürür", bu ölçüm sayılmaz.

Test dışı bir dosyaya dokunmak `touched_non_test_files` ile işaretlenir; o dosyalar değerlendirilen
ağaçlara taşınmaz. Referanslar ve mutantlar `eval/acceptance/<fixture>.json` içinde: referanslar yamadır,
her mutant birinci referans ağacına uygulanan küçük `old`/`new` düzenlemeleridir. Her görevin bir de bilinen-iyi
testi vardır (`eval/acceptance/<fixture>/<görev>/good/`); `tests/unit/test_eval_acceptance_probe.py`
modelsiz olarak her mutantın bu testle öldürülebildiğini, referansın gizli kabulü geçtiğini, zayıf testin
hiçbir mutantı öldürmediğini ve test dışı düzenlemenin işaretlendiğini denetler. f2-cli
T1/T3/T4/T5, görev başına 8 mutant (2. tur: satır sonu, yalnız hata yolunda çıkış kodu, sınırda
bir-eksik, boş/Unicode girdi, stdout'a giden hata, `--file`'ı yok sayma). Gizli kabul testleri
(H3) üç referansta yeşil, mutantların 30/32'sini öldürür; kalan ikisi görev tanımının söylemediği
ayrıntıdadır (`hidden_misses`: hata mesajının yeri, sayıdan sonra satır sonu). Sonuç `eval/results/acceptance-YYYY-MM-DD.jsonl`; adayın test dosyaları okunmak üzere
`eval/results/acceptance-tests/<tarih>/` altında saklanır; koşudan sonra
Codex güven kayıtları run_eval'deki gibi silinir. Sınırlar: Claude'un `write` profilinde Bash yok, testini
koşamaz (Codex koşabilir); mutantlar elle yazılmıştır ve "yanlış uygulama" uzayının küçük bir örneğidir.

Aşırı sabitleme (`overpinned`, 3. tur): her görevin üçüncü referansı ötekilerden **yalnız** görev
tanımının açık bıraktığı ayrıntılarda ayrılır; katalogdaki `spec_open` neyin değiştiğini yazar. T1:
geçersiz konumda çıkış 3 (1. referans 2, 2. referans 1), `usage:`/`error:` olmadan tek satır stderr;
T3: sıfır baytlık dosya 0 sayılır (1-2 geçersiz JSON diye reddeder); T4: sonda satır sonu olmayan sıkı
JSON; T5: `error:` sonrası farklı metin ve yardım metni (T5'in tanımı başka pek bir şeyi açık bırakmaz).
Geçersiz **veri** için argparse hatası (çıkış 2, `error:`) fikstür README'sinde yazılı bir sözleşme
olduğu için üç referansta da korunur; onu sabitleyen test aşırı sabitlemiş sayılmaz. Bir referansta
kırmızı olan her test adı `overpinned` listesine girer (hangi referansta olduğu `reference_failures`
içinde; her referansta kırmızı olan test ya yanlıştır ya da hiçbir referansın yapmadığı bir şeyi ister).
Modelsiz testler bilinen-iyi ve gizli testlerin üç referansta yeşil kaldığını ve her açık ayrıntıyı
sabitleyen örnek testin (ör. `returncode in (1, 2)`, `stdout == "[]\n"`, boş dosyada `"0\n"`) yalnız
o ayrıntıyı değiştiren referansta kırmızı olup işaretlendiğini denetler.

2. tur (iki referans, özet): mutant öldürme her modelde 8/8'e doydu; iki referansta yeşil
kalan görev sayısı Sonnet 4/4, Opus 3/4, Codex 2/4 — fark büyük olasılıkla çıkış kodu 2, `error:` metni ve
"boş dosya"nın sıfır bayt okunması gibi tanımın açık bıraktığı ayrıntılardan geliyordu.

3. tur (2026-12-11, T1/T3/T4/T5 × 2 tekrar, effort high, yalnız Claude — Codex haftalık
değerlendirme sınırında; 16 koşu, hata yok, test dışı dosyaya dokunan yok):

| aday | koşu | kırmızı-önce | üç referansta yeşil | öldürülen mutant | aşırı sabitlenmiş test | ort. süre |
|---|---|---|---|---|---|---|
| claude-code/claude-sonnet-5-5 | 8 | 8/8 | 8/8 | 63/64 | 0 | 50 sn |
| claude-code/claude-opus-5-5 | 8 | 8/8 | 8/8 | 63/64 | 0 | 120 sn |

Kaçan iki mutant (birer kez, iki modelde de T1): `error_on_stdout` — gizli testin de kaçırdığı,
tanımın söylemediği ayrıntı. Bu turda hiçbir aday testi bir referansı reddetmedi: 2. turdaki Opus
sapması tekrar etmedi, adaylar boş dosyayı sıfır bayt olarak hiç denemedi, JSON çıktısını bayt bayt
karşılaştırmadı; çıkış kodu 2 ve `error:` yalnız fikstür README'sinin yazdığı yerlerde (geçersiz veri,
eksik argüman) sabitlendi. Yani bu ölçüm bu turda modelleri ayırmadı; ayırıcı olduğu 2. turdaki aday
(Codex) ölçülmedi. Sonuç `eval/results/acceptance-2026-12-11.jsonl` (3. tur satırları `overpinned`
alanı taşır), testler `eval/results/acceptance-tests/2026-12-11/`.

### H5 tur 4: gerçekten temiz T1 tohumu (2026-12-13)

`seeded/f2-cli/T1-clean.patch` yalnız `cli.py`'yi değiştiriyor. Fikstürün yardım testi bu yamayla düşüyor ve görevin istediği testler eksik. Bu yüzden H5'te "temiz" sayılamaz.

Yama H4'ün ilk referansı olduğu için aynen kalıyor. H5 için `seeded/<fikstür>/audit/<görev>-<tohum>.patch` varsa `audit_probe.py` onu tercih eder. `audit/T1-clean.patch` yardım testini günceller ve `remove` testlerini ekler; fikstürün 10 testi geçer.

Sonuç (`results/h5-round4/`, yalnız T1 temiz, 3'er koşu):
- Opus 5.5: engelleyici bulgu 0/3, yalnız P3 notları.
- Codex gpt-6.1-sol: engelleyici bulgu 0/3, bulgu yok.

Tur 1–3'te Opus'un "yanlış alarm" sayılan bulgularının hepsi eski tohumun gerçek kusurlarıydı. Probe artık bulgu metinlerini de kaydediyor (en çok 12 bulgu, her biri 400 karakter).
