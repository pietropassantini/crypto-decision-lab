# E06-KRONOS-ZS — CP-E06.0 Audit preliminare

**Data:** 2026-11-27 · **Autore:** Claude Opus 5.5 (claude-opus-5-5) · **Branch:** `feat/e06-kronos-zero-shot`
**Commit base:** `9899f87c3067170da5f4ae8f77833cde63a5d553` (main = origin/main, verificato con `git fetch`)
**Stato:** audit in sola lettura. Nessun codice modificato, nessuna inferenza Kronos, nessuna finestra sperimentale letta
per calcolare metriche.

## 1. Stato del repository e del backlog

| Voce | Osservato |
|---|---|
| main | `9899f87 E05-P1: preregister spec`, uguale al commit noto al coordinatore |
| Working tree | un solo file non tracciato `docs/REVIEW-INDEP-2026-11-15-pierpaolo.md`, non toccato |
| Backlog | S00–S06, S08, S09, E01–E05 VERIFIED; S07 IN_REVIEW; E05-P1 IN_PROGRESS (PREREGISTERED, sessione ufficiale non ancora avviata, PRE-3) |
| Esperimenti forecasting precedenti | S02-CP01/CP02/CP05R/CP06A: Timestral-209M zero-shot (rev. `9874d252…`), lookback 168, orizzonte 24, stride 24, 2053 finestre (CP06A-v2: tutte) |
| Sovrapposizioni con E06 | nessun esperimento Kronos; E06 si sovrappone a S02-CP06A per **dati, cutoff e baseline** (stesso snapshot, stessa ora di cutoff 00:00 UTC) |
| Suite test | vedi §9 |

## 2. Architettura rilevata (rilevante per E06)

- **Dati.** Unica sorgente di ricerca nel catalogo: `BTCUSDT-1h-raw-v1` (`config/dataset-catalog.json`), snapshot
  congelato 2021-01-01 → 2026-10-23T16:00Z, 50 906/50 920 righe, 19 anomalie (14 mancanti, 5 close irregolari),
  `source_manifest_sha256 75663276…`. I chunk Parquet contengono **OHLCV completo** (open, high, low, close, volume,
  quote_volume, trades, taker_buy_*). L'indice `forecast-windows.parquet` esclude le finestre che toccano anomalie
  (nessuna imputazione).
- **ETHUSDT: assente.** Nessun chunk, manifest o voce di catalogo. `sync.sync(symbol, …)` e `freeze.freeze` sono
  generici sul simbolo e riutilizzabili per un dataset `ETHUSDT-1h-raw-v1` separato (richiede download da rete: vedi §8).
- **Ammissione e isolamento CP08.** `dataset_catalog.assert_research_admissible` / `load_market` applicano quattro
  guardie (ruolo, percorso `data/forward`, provenienza del manifest, alias per digest dei chunk). `forward_isolation`
  offre `guard_research_path`/`guard_research_output`. L'archivio `data/forward/BTCUSDT-1h-forward-v1` **esiste in
  questo checkout**: E06 deve leggere i dati solo tramite `load_market` e scrivere solo dopo `guard_research_output`.
- **Contratto di forecasting esistente.** Non esiste un'interfaccia provider: Timestral è chiamato inline in
  `forecast_smoke.py`, `forecast_batch.py`, `forecast_expansion.py` (`TimestralForecaster.from_pretrained(...).forecast`,
  import lazy di `torch`/`timestral`). Il formato comune è `canonical.py` (`cdl.canonical.v1`): solo h24, colonne
  `timestral_*`, `MODELS = ("timestral", "naive", "ridge", "histgb")`. Non è generalizzabile a più orizzonti/modelli
  senza cambiare uno schema usato da CP05R, CP06A e dashboard → E06 avrà uno schema proprio, non modificherà `canonical`.
- **Semantica temporale (verificata nel codice).** Indice = open time UTC della barra. Per un cutoff T
  (`forecast_start_utc`): contesto = barre con open in [T−L, T), l'ultima chiude a T (−1 ms); target di orizzonte h =
  close della barra con open T+(h−1)h, disponibile a T+h. Ancora = close della barra T−1h. Coerente con
  `decision_contract` (ingresso all'open della barra T). `canonical.target_timestamp` usa la stessa convenzione.
- **Protocollo sperimentale.** `experiment_protocol.py` (E04+) è specifico per strategie di trading: griglie di
  `RunConfig`, criteri E01 su rendimento netto, trade, turnover. Riutilizzabili per E06: `load_spec` (pattern: stato
  `PREREGISTERED`, finestre ordinate e disgiunte), scrittura write-once e `preregistration.json` prima della lettura
  dei dati, digest sha256 della specifica con a-capo LF (come E05-P1), `guard_research_output`. Non riutilizzabili:
  selezione e criteri di accettazione (vanno riscritti per metriche predittive).
- **Decision Model / Strategy Studio.** `decision_model.py` lavora su feature tabellari (`momentum_24h` ecc. da
  `dataset_builder`); `studio.py` configura run del motore S03 su sorgenti del catalogo. Nessun punto d'aggancio per
  feature probabilistiche: in E06 si definisce solo il contratto delle feature `kronos_*` (CP-E06.7), senza collegarlo.
- **Dashboard.** Streamlit + Plotly, con `dashboard/forecast_adapter.py` e `components/forecast_inspector.py`,
  `model_comparison.py` già orientati a Timestral h24: base per la vista Kronos in sola lettura.
- **Packaging.** `pyproject.toml`: core senza torch; extra `forecast = [torch, timestral @ git+…]`. Kronos va in un
  extra separato (es. `kronos`), mai nel core.

## 3. Componenti riutilizzabili

| Componente | Uso in E06 |
|---|---|
| `dataset_catalog.load_market`, `assert_research_admissible` | unico accesso ai dati; isolamento CP08 e anti-alias |
| `forward_isolation.guard_research_output` | ogni directory di output del runner |
| `freeze.generate_windows` (logica) | regole di validità finestra: tutte le ore di contesto e target reali e non anomale |
| `sync.sync` + `freeze.freeze` | eventuale dataset ETHUSDT separato con manifest e QC |
| `forecast_smoke.evaluate`, `canonical` | solo come riferimento di convenzioni (unità decimali, target T+h−1) |
| Pattern write-once, `.tmp` + `os.replace`, rifiuto di directory miste (`forecast_batch`, `forecast_expansion`) | runner riprendibile |
| Archivio Timestral CP06A-v2 (2053 finestre, L=168, h1..h24 orari, rev. `9874d252`) | baseline Timestral **senza nuova inferenza** se E06 usa cutoff giornalieri 00:00 e lookback 168 per Timestral |
| `experiment_protocol.load_spec` (pattern), sha256 LF di `protocol_integrity.normalize_lf` | preregistrazione |

## 4. Kronos upstream (audit dalla documentazione, nessun codice eseguito)

| Voce | Osservato | Verificato |
|---|---|---|
| Repository | `shiyu-coder/Kronos`, branch di default `master`; ultimo commit `67b630e67f6a18c9e9be918d9b4337c960db1e9a` (2026-04-13, PR #243) | sì (API GitHub) |
| Fix rilevanti recenti | `edee1e5` "Fix data leakage in normalization window (#227)"; `22140cd` fix `top_k` | sì (messaggi commit); contenuto da leggere in CP01 |
| Licenza codice / pesi | MIT / MIT, repo HF non gated | sì |
| Kronos-mini | 4,1 M param., tokenizer `Kronos-Tokenizer-2k`, contesto 2048; HF rev `f4e68697d9d5aed55cef5c96aabc3376bcad9f81` | sì |
| Kronos-small | 24,7 M, `Kronos-Tokenizer-base`, contesto 512; rev `901c26c1332695a2a8f243eb2f37243a37bea320` | sì |
| Kronos-base | 102,3 M, `Kronos-Tokenizer-base`, contesto 512; rev `2b554741eca47781b64468546e77fef3e85130e6` | sì |
| Tokenizer | base rev `0e0117387f39004a9016484a186a908917e22426`; 2k rev `26966d0035065a0cae0ebad7af8ece35bc1fb51c` | sì |
| Kronos-large | 499,2 M, **non rilasciato** | sì |
| Dipendenze | `torch>=2.0.0`, `einops==0.8.1`, `huggingface_hub==0.33.1`, `pandas==2.2.2` (e `pandas` non vincolato), `safetensors==0.6.2`, `matplotlib`, `tqdm`; Python 3.10+. Nessun `setup.py` verificato: probabile uso da sorgente | parziale |
| Input | DataFrame con `open, high, low, close` obbligatori; `volume`, `amount` facoltativi. Senza volume: volume e amount = 0. Con volume senza amount: **amount = volume × media(OHLC)** (approssimazione non documentata). NaN → errore | sì (lettura codice) |
| Timestamp | 5 feature dal calendario: minuto, ora, giorno della settimana, giorno, mese (no anno). `x_timestamp`/`y_timestamp` come Series datetime (`.dt`) | sì (lettura) |
| Normalizzazione | per istanza e colonna sul solo contesto: `(x−mean)/(std+1e-5)`, clip ±5; inversa senza clip | sì (lettura) |
| Contesto | `max_context` default 512 per tutti i modelli (per mini va passato 2048); oltre il limite il contesto è troncato alle ultime `max_context` barre | sì (lettura) |
| Generazione | autoregressiva con `T`, `top_k`, `top_p`, `sample_count`; i percorsi sono generati in parallelo e poi **mediati**: `preds = np.mean(preds, axis=1)`. `predict()` restituisce solo la media: **nessun percorso singolo, nessun quantile** | sì (lettura) |
| Seed | nessun `manual_seed` nel modulo: stocastico salvo seed del chiamante | sì (lettura) |
| Output | DataFrame `open, high, low, close, volume, amount` indicizzato da `y_timestamp` | sì |
| Pretraining | ">12 miliardi di K-line da 45 exchange", 7 frequenze; Binance incluso (~997 asset crypto/perpetual), esempio BTC/USDT; **dati fino a giugno 2024** secondo il paper (arXiv 2508.02739) | **parziale**: la data è emersa da una sintesi del testo, non da citazione letterale. Da confermare verbatim in CP01 |

## 5. Gap tecnici

1. **Percorsi campionati.** `predict()` media i campioni prima della denormalizzazione. Per H2 serve un'estensione
   circoscritta nel nostro adapter: replicare `auto_regressive_inference` dalla revisione bloccata restituendo il tensore
   `[batch, sample_count, pred_len, 6]` prima di `np.mean`, con test di equivalenza: media dei nostri percorsi ==
   output di `predict()` con lo stesso seed. Nessuna distribuzione ricostruita dalla sola media.
2. **Mapping colonne.** Il nostro `quote_volume` è il volume in USDT, equivalente di `amount`: lo passiamo
   esplicitamente per evitare l'approssimazione upstream. Va dichiarato nella specifica.
3. **Contratto provider.** Non esiste; va introdotto (CP-E06.2) come modulo nuovo, senza toccare
   `forecast_smoke/batch/expansion` (artefatti S02 congelati). Adapter Timestral: lettore dell'archivio CP06A-v2
   (stessa revisione), più eventuale inferenza nuova solo per lookback diversi da 168.
4. **Schema predizioni multi-orizzonte.** Nuovo schema `cdl.e06.forecast.v1` (h ∈ {1,4,8,24}, quantili, digest input).
5. **Protocollo predittivo.** Selezione, test statistici (block bootstrap / Diebold-Mariano con HAC) e criteri vanno
   scritti; non esistono nel repo (`experiment_protocol` è per trading).
6. **Runtime GPU.** Questa macchina (Windows, Python 3.14.0, torch 2.15.0+cpu, nessuna GPU) serve solo a smoke CPU.
   Il benchmark GPU va eseguito su Sirio dall'operatore o con accesso concesso. Compatibilità di `einops==0.8.1` e
   `huggingface_hub==0.33.1` con Python 3.14 non verificata.
7. **Installazione Kronos.** Il repo non risulta pacchettizzato: proposta = clone al commit `67b630e` in una
   directory ignorata da Git (`var/vendor/kronos`), verifica del tree hash, import tramite percorso esplicito
   dall'adapter. Alternativa: vendoring dei soli file `model/` con licenza MIT. Da decidere (§8).

## 6. Rischi di leakage e contaminazione

| Tipo | Rischio | Mitigazione proposta |
|---|---|---|
| 1. Leakage di pipeline | normalizzazione su finestre che includono il target (bug upstream #227, corretto); feature calendario di `y_timestamp` (lecite: note in anticipo); finestre che includono barre anomale; uso dell'ultima barra non chiusa | revisione bloccata dopo il fix; contesto passato tagliato a [T−L, T) prima di chiamare Kronos; test di causalità che altera i dati ≥ T e verifica output identico; validità finestra come `freeze.generate_windows` |
| 2. Contaminazione da pretraining | BTCUSDT Binance quasi certamente nel corpus fino a (dichiarato) 2024-06. Le 1209 finestre giornaliere 2021-01 → 2024-06 sono probabilmente viste da Kronos | finestre di valutazione solo dopo la data di cutoff + margine; dati pre-cutoff solo come analisi esplorativa etichettata "retrospettiva, contaminata". Se la data non è confermata verbatim, **tutta l'evidenza storica è retrospettiva con rischio di contaminazione** e solo E06-P1 è evidenza pulita |
| 3. Riutilizzo di storico già osservato | 2021-02 → 2026-10 usato da E01–E05 e S02 (Timestral h24 su tutte le 2053 finestre, risultati noti all'agente e al coordinatore) | dichiararlo come minaccia; nessuna scelta di finestre o soglie guardando metriche Timestral note; holdout pulito solo prospettico (E06-P1) con raccolta dedicata |
| CP08 | `data/forward/BTCUSDT-1h-forward-v1` presente nel checkout | solo `load_market`; test che il runner rifiuti percorsi forward e alias |
| Post-cutoff disponibile | 844 finestre giornaliere 2024-07-01 → 2026-10-22 nel snapshot (stride 24, L=168): a h24 non sovrapposte ≈ 844 osservazioni, sufficienti per la conferma ma non per tre finestre larghe | ripartizione da fissare in CP-E06.3 |

## 7. Proposta di integrazione

```
src/crypto_decision_lab/
  forecast_provider.py      # contratto: ForecastRequest, PointForecast, QuantileForecast, SamplePaths, provenance; stdlib+numpy/pandas
  kronos_provider.py        # KronosForecastProvider: import lazy di torch/Kronos, percorsi campionati, seed, digest
  timestral_provider.py     # adapter: lettore archivio CP06A-v2 (+ inferenza opzionale stessa revisione)
  forecast_baselines.py     # random walk, momentum fisso, bootstrap empirico dei rendimenti (solo dati ammessi < T)
  forecast_metrics.py       # MAE, RMSE, direzione, pinball, coverage, Brier, CRPS da campioni, block bootstrap/DM-HAC
  kronos_experiment.py      # runner develop / select / evaluate, riprendibile, write-once
  dashboard/components/kronos_research.py   # CP-E06.7, sola lettura
scripts/e06_kronos_benchmark.py              # CP-E06.1, dati sintetici
config/experiments/E06-kronos-zero-shot-v1.json   # DRAFT
docs/E06-kronos-zero-shot.md, docs/E06-CP01-runtime.md, docs/REVIEWER-PROMPT-E06.md
E06-HANDOFF.yaml
pyproject.toml              # solo nuovo extra `kronos`
Crypto_Decision_Lab_PRD.md  # nuova riga E06, nessuna riga esistente modificata
tests/test_forecast_provider.py, test_kronos_provider.py (con modello finto), test_forecast_metrics.py, test_kronos_experiment.py
```

File esistenti **non** modificati: `canonical.py`, `forecast_*.py`, `experiment_protocol.py`, configurazioni E05/E05-P1,
snapshot e manifest. I test Kronos usano un modello finto quando torch/Kronos non sono installati (skip esplicito
per i test che richiedono i pesi).

Proposta di disegno per H3 (controllo): stesso modello e stessa revisione, due input — OHLCV+amount completo vs
"solo close" (O=H=L=C=close, volume e amount assenti). Isola il contributo delle covariate dall'architettura; il
confronto con Timestral resta un confronto tra modelli, non una prova su H3.

## 8. Decisioni richieste al coordinatore e deviazioni dall'incarico

| # | Decisione | Proposta dell'agente |
|---|---|---|
| D1 | Installazione Kronos: clone a commit bloccato in directory ignorata vs vendoring dei file `model/` (MIT) nel repo | clone bloccato + verifica hash; vendoring solo se Sirio non ha rete |
| D2 | Download ETHUSDT da API pubblica Binance (rete) per un nuovo snapshot `ETHUSDT-1h-raw-v1` | sì, stessa pipeline `sync`/`freeze`, catalogo `research`; altrimenti replica dichiarata non eseguita |
| D3 | Accesso a Sirio per CP-E06.1 (GPU) | l'operatore esegue lo script di benchmark e restituisce il JSON; nessuna installazione di sistema |
| D4 | Valutazione solo su dati post-giugno-2024 (dato da confermare) | sì; pre-cutoff solo esplorativo |
| D5 | Baseline Timestral: riuso archivio CP06A-v2 (L=168, cutoff giornalieri) invece di nuova inferenza per L=128/256/512 | riuso; Timestral confrontato alla sua configurazione già congelata, dichiarato come tale |
| D6 | Cadenza dei cutoff: giornaliera 00:00 UTC (coerente con CP06A, osservazioni h24 non sovrapposte) vs oraria | giornaliera per la conferma; eventuali cutoff aggiuntivi solo con test HAC/blocchi |

Deviazioni rispetto all'incarico:

- L'incarico chiede di esaminare "Test relativi"; la suite completa è eseguita su questa macchina Windows, non su Sirio.
- La disponibilità dei singoli percorsi richiede codice nostro che replica una funzione upstream (gap 1): è
  un'estensione circoscritta e testata per equivalenza, non una modifica di Kronos.
- Non avvio benchmark né download prima dell'approvazione di D1–D3.

## 9. Test baseline

Comando: `python -m pytest -q -p no:cacheprovider` su `9899f87`, Windows 11, Python 3.14.0.

Esito: **623 passed, 0 failed** in 1662 s (27 min 42 s), exit code 0. Riferimento precedente: 620 passed (review GLM-5.3 del 2026-11-16).

## 10. Criteri di accettazione CP-E06.0

| Criterio | Esito | Evidenza |
|---|---|---|
| Audit documentato | PASS | questo file |
| Commit base identificato | PASS | `9899f87`, uguale a origin/main |
| Componenti riutilizzabili identificati | PASS | §3 |
| Leakage e contaminazione censiti | PASS | §6 (data di cutoff del pretraining da confermare verbatim) |
| Test baseline eseguiti | PASS | §9: 623 passed su `9899f87` |
