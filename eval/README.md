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
