# E06 — Kronos Zero-Shot Forecasting

**Stato:** specifica `config/experiments/E06-kronos-zero-shot-v1.json` in **DRAFT** — **WAITING_INDEPENDENT_REVIEW**
(revisione delta, dopo la prima revisione GPT-6.2 BLOCKED e la correzione di R56–R64, §12).
Nessuna previsione è stata generata su dati reali di sviluppo, validazione o conferma.
**Branch:** `feat/e06-kronos-zero-shot` · **Autore:** Claude Opus 5.5 · **Aggiornato:** 2026-11-27

Obiettivo: scoprire se Kronos prevede BTCUSDT zero-shot meglio di baseline semplici, non dimostrarlo. Un REJECTED o un
INCONCLUSIVE ben motivati sono esiti validi.

| Livello | Esperimento | Domanda |
|---|---|---|
| Questo | E06 | Kronos ha capacità predittiva fuori campione? |
| Dopo | E06-P1 | La capacità si conferma su dati nuovi, raccolti prospetticamente? |
| Futuro | E07 | Le previsioni migliorano una strategia dopo i costi? |

## 1. Checkpoint

| CP | Contenuto | Stato | Evidenza |
|---|---|---|---|
| CP-E06.0 | Audit | PASS | `docs/E06-CP00-audit.md` |
| CP-E06.1 | Runtime bloccato e benchmark | PASS | `docs/E06-CP01-runtime.md`, `reports/e06/` |
| CP-E06.2 | Contratto Forecast Provider | PASS, soggetto a revisione | `docs/E06-forecast-provider-contract.md` |
| CP-E06.3 | Specifica | DRAFT con D1–D8 decise, **WAITING_INDEPENDENT_REVIEW** | specifica, questo documento |
| PRE-ETH | Snapshot ETHUSDT | DONE | `reports/e06/pre-eth.json` |
| CP-E06.4 | Runner | implementato; R56–R63 corretti; test sintetici verdi; in attesa di revisione delta | `src/crypto_decision_lab/kronos_experiment.py`, §8, §12 |
| CP-E06.5 | Esecuzione storica | BLOCKED: revisione indipendente e preregistrazione | — |
| CP-E06.6–8 | Protocollo prospettico, dashboard, revisione finale | TODO | — |

Revisione indipendente obbligatoria prima della preregistrazione:
- prima revisione: `docs/REVIEW-INDEP-2026-11-27-gpt-6.2-E06-PRE.md`, esito BLOCKED;
- revisione delta: `docs/REVIEWER-PROMPT-E06-PRE-R2.md`.

## 2. Decisioni del coordinatore

| # | Decisione | Data |
|---|---|---|
| D1 | Clone Kronos bloccato al commit `67b630e`, tree verificato | 2026-11-27 |
| D2 | ETHUSDT con `sync` + `freeze` | 2026-11-27, eseguita (§6) |
| D3 | GPU su Sirio | 2026-11-27 |
| D4 | Alternativa A: tre finestre dopo il cutoff dichiarato del pretraining | 2026-11-27 |
| D5 | Confronto controllato a L=168 e confronto operativo; 168 tra i lookback | 2026-11-27 |
| D6 | Alternativa A: un cutoff al giorno alle 00:00 UTC | 2026-11-27 |
| D7 | `amount` = `quote_volume` reale dai chunk verificati | 2026-11-27, implementata |
| D8 | Timestral senza revisione ricalcolato alla revisione bloccata, in artefatti separati | 2026-11-27, implementata nel runner |
| — | S = 128; seed = ore dall'epoch Unix del cutoff | 2026-11-27 |
| — | Metrica primaria, soglie e budget approvati come impostazione, salvo revisione indipendente | 2026-11-27 |

Le alternative scartate per D4 e D6, con motivazioni e conseguenze, restano nella specifica sotto `resolved_decisions`.

## 3. Finestre, cutoff, embargo

| Finestra | Intervallo | Cutoff validi |
|---|---|---|
| Sviluppo | 2024-07-01 → 2025-03-01 | 243 |
| Validazione | 2025-03-01 → 2025-11-01 | 245 |
| Conferma | 2025-11-01 → 2026-10-23 | 356 |

- **Cutoff:** uno al giorno alle 00:00 UTC.
- **Embargo:** nessuna sovrapposizione dei target tra finestre. T appartiene a una finestra se `start ≤ T` e
  `T + 24h ≤ end`, quindi i 24 close target di ogni cutoff stanno nella sua finestra. L'unica grandezza che tocca la
  finestra successiva è l'uscita negoziabile diagnostica dell'ultimo cutoff: l'open della prima barra della
  finestra dopo, mai usata in un criterio.
- **Contesti a cavallo del cutoff del pretraining:** con L=512 il contesto del 2024-07-01 parte dal 2024-06-09
  16:00. Ogni cutoff fino al 2024-07-22 (contesto dal 2024-06-30 16:00) contiene barre di input anteriori al
  2024-07-01. Sono input, non target; nessun target è anteriore al 2024-07-01. È tra le minacce della specifica.
- **Validità di un cutoff:**
  - esistono e non sono anomale le 512 barre di contesto, le 24 barre target e la barra di uscita (open a T+24h);
  - il conteggio usa solo i timestamp e l'elenco delle anomalie;
  - vale per tutti i modelli, quindi i cutoff sono comuni.

## 4. Metrica primaria e criteri

**Skill MAE contro il random walk a 24 h:** `skill = 1 − mean|e_K| / mean|e_RW|`.
- Errori in unità di rendimento rispetto all'ancora.
- Il punto Kronos è la mediana dei 128 percorsi (mediane con mediane).

**Test.**
- H0: skill ≤ 0 contro H1: skill > 0.
- Diebold-Mariano unilaterale sul differenziale `d = |e_RW| − |e_K|`, con:
  - HAC Newey-West (kernel di Bartlett, lag `floor(4(n/100)^(2/9))`: 4 per n=245, 5 per n=356);
  - correzione Harvey-Leybourne-Newbold con h=1;
  - t di Student con n−1 gradi di libertà.
- **Il test verifica un miglioramento sopra zero.** La soglia pratica δ = 0,02 si applica alla stima puntuale,
  non dentro il test.

**Intervalli.** Stationary bootstrap (blocco medio 7, B = 10.000, seed 20261127). Per ogni finestra si riportano il
**limite inferiore** unilaterale al 95% e il **limite superiore** unilaterale al 95%, che insieme formano un intervallo
bilaterale al 90%.

| Esito | Regola |
|---|---|
| CANDIDATE | validazione: p < 0,05 e skill ≥ 0,02; conferma: p < 0,05 e skill > 0 |
| REJECTED | validazione non superata e limite superiore unilaterale 95% < 0,02 (miglioramento rilevante escluso) |
| INCONCLUSIVE | campione sotto il minimo (200 / 300); skill non definita; validazione non superata senza escludere 0,02; validazione superata e conferma no |
| INVALID | violazione di integrità; fallimenti della configurazione selezionata oltre l'1% dei cutoff validi; nessun candidato ammissibile; previsioni di valutazione prima del commit della selezione |

CANDIDATE non autorizza paper o live trading.

**Casi degeneri dichiarati.**
- MAE di riferimento nulla: skill non definita, finestra INCONCLUSIVE.
- Varianza HAC nulla o a livello di arrotondamento (deviazione di lungo periodo ≤ 1e-9 · max|d|): test DEGENERATE
  con p = 1.
- Meno di 10 coppie: test non eseguito.
- Repliche bootstrap con MAE di riferimento nulla: scartate e contate.

## 5. Selezione, popolazioni, fallimenti, molteplicità

**Selezione (solo sviluppo).**
- Calcolo la skill a h=24 dei candidati ammissibili; `best` è la skill massima.
- Il gruppo di parità comprende i candidati con skill ≥ `best − 0,001`. La tolleranza si misura dalla migliore
  skill assoluta, quindi l'esito non dipende dall'ordine dei candidati. Test: con 0,1000 / 0,0992 / 0,0984 il terzo
  resta fuori, anche se dista meno di 0,001 dal secondo.
- Nel gruppo vince il modello più piccolo, poi il lookback più corto.
- È ammissibile un candidato fallito su al massimo l'1% dei cutoff di sviluppo (2 su 243).

**Popolazioni preregistrate.**

| Popolazione | Definizione |
|---|---|
| `data_valid` | cutoff validi per finestra, scritti in `populations.json` prima di ogni previsione; **denominatore fisso** dei tassi di fallimento |
| primaria | `data_valid` ∩ cutoff con previsione valida della configurazione selezionata e del random walk; **congelata** in `primary_population.json` prima che giri qualunque provider secondario |
| secondaria | popolazione primaria ∩ cutoff validi per tutti i provider di quel confronto; elencata per confronto in `report.json` |

**Esclusioni ammesse** (preregistrate):
- cutoff non `data_valid`;
- errore di contratto del provider;
- OOM CUDA dopo un tentativo con cache svuotata.

Mai per grandezza dell'errore, regime o esito.

**Fallimenti.**
- La configurazione selezionata oltre l'1% dei `data_valid` (più di 2 su 245, più di 3 su 356) rende l'esito INVALID.
- Un provider secondario oltre l'1% rende INVALID_SECONDARY i suoi confronti in quella finestra, senza toccare il
  risultato primario.
- Un fallimento è un record scritto una sola volta, mai rigenerato con un altro seed.

**Molteplicità.**
- Il test primario è unico per finestra, senza correzione.
- Holm si applica **separatamente per finestra**: validazione e conferma non si mettono mai insieme.
- Famiglie per finestra: S1 (15 test), S2 = H2 (4), S3 = H3 (2), S4 = D5 controllato (24).
- Lo sviluppo serve solo alla selezione e non ha test.

## 6. PRE-ETH (prerequisito obbligatorio, completato)

```
python -m crypto_decision_lab.cli sync --symbol ETHUSDT --start 2021-01-01T00:00:00Z --end 2026-10-23T16:00:00Z --output-dir data --mode audit
python -m crypto_decision_lab.cli freeze --manifest data/manifests/ETHUSDT_1h_1609459200000_1792771200000.json --output-dir data --snapshot-dir data/snapshots/ETHUSDT-1h-raw-v1 --lookback 168 --horizon 24 --stride 24
```

| Voce | Valore |
|---|---|
| `source_manifest_sha256` | `e70242462af381ea24a3f326b0b2ceca2cfcf3576f22b64a30e0c90604e971dc` |
| Righe | 50.906 / 50.920; le 14 ore mancanti sono le stesse di BTCUSDT; 5 close irregolari; 7 chunk in quarantena inclusi in sola lettura; `REQUIRES_REVIEW` come BTCUSDT |
| Anomalie dal 2024 | nessuna (243 / 245 / 356 cutoff validi, come BTCUSDT) |
| Catalogo | `ETHUSDT-1h-raw-v1`, ruolo `research`; ammissione e `amount` reale verificati (70 chunk) |
| Identità | primo close 734,07; correlazione dei rendimenti con BTC 0,84; non identico a BTC |
| Git | snapshot e 70 chunk citati tracciati come per BTCUSDT (convenzione S00A) |

**Difetto trovato e corretto.** Su Windows `sync` scriveva nel manifest percorsi con `\`, che su Linux non si
risolvono. Ora usa `as_posix()`; test `tests/test_sync.py::test_manifest_chunk_paths_are_posix_on_every_os`, che
fallisce senza la correzione. Il manifest ETH è stato rigenerato dagli stessi chunk, senza nuovo download. Lo
snapshot BTC non è toccato.

## 7. Budget su Sirio (S = 128)

| Fase | Ore GPU |
|---|---|
| Sviluppo, 12 candidati × 243 cutoff | 11,7 |
| Valutazione: selezionata, H3, D5 controllato, ETH | da 5 a 46 |
| **Totale preregistrato** | **circa 17–58** (tetto 72) |
| Retrospettiva esplorativa | fino a 18,9 (tetto 20) |

- Il runner svuota la cache CUDA tra un modello e l'altro e limita il processo al 75% della memoria GPU.
- **L'agente non ferma il server LLM su Sirio:** lo decide l'operatore.
- Timestral (ricalcolo e verifica) gira su CPU e richiede il pacchetto `timestral` nel venv di esecuzione.

## 8. Runner CP-E06.4

```
python -m crypto_decision_lab.kronos_experiment status   --spec config/experiments/E06-kronos-zero-shot-v1.json
python -m crypto_decision_lab.kronos_experiment develop  --spec config/experiments/E06-kronos-zero-shot-v1.json
# copiare data/experiments/E06-kronos-zero-shot-v1/selection.json in reports/e06/selection.json e committarlo
python -m crypto_decision_lab.kronos_experiment evaluate --spec config/experiments/E06-kronos-zero-shot-v1.json
```

**Protezioni** (tutte coperte da test sintetici):

| Protezione | Comportamento |
|---|---|
| Ammissione (R56) | specifica PREREGISTERED **e** registro ufficiale `reports/e06/REGISTER.json` committato senza modifiche, con stesso `experiment_id`, `spec_path`, sha256 LF della specifica (byte letti una volta) ed `executable_sha256` del codice in esecuzione. Controllo fatto prima di leggere dati o creare cartelle |
| Percorso dei test | `Experiment.fixture`: non raggiungibile dalla CLI; vuole una cartella di output esplicita e mercati marcati `fixture`. La produzione rifiuta i mercati `fixture` |
| Ripresa (R57) | `preregistration.json` blocca sha256 della specifica, digest dei file eseguibili e identità del runtime (Python, NumPy, pandas, torch, CUDA, cuDNN, device, GPU, commit Kronos). Alla ripresa una differenza è rifiutata prima di nuove previsioni. Il commit di `selection.json` non cambia il digest eseguibile |
| Legame dei record (R59) | buste scritte una volta, legate a dataset, finestra, configurazione, cutoff e richiesta. Al riuso e alla valutazione si verificano: legame, digest del record e dei campioni, campi della richiesta, identità attesa del provider (revisioni, sampling, modalità di input, sorgente di `amount`) e digest del contesto ricalcolato dai dati ammessi. Popolazioni congelate legate a specifica, dataset, finestra e configurazioni |
| Pubblicazione (R58) | parquet atomico, poi report, estratti, manifest e infine `COMPLETE.json`. Un run è concluso solo con `COMPLETE.json`, e ogni lettura verifica tutto il manifest. Senza `COMPLETE.json` gli artefatti finali vengono scartati e ricostruiti dai record |
| Preflight e budget (R61) | prima di ogni previsione: pesi e checkout Kronos, `timestral` importabile, pin dell'archivio, controllo di ricalcolo Timestral (prima dello sviluppo), GPU. `budget.json` accumula il tempo per fase; oltre 1,5 × stima + 600 s, o oltre 72 h in totale, il run va in pausa e riparte solo con `authorize-budget` del coordinatore. Cache CUDA svuotata a ogni configurazione, frazione di memoria 0,75 |
| Ordine delle fasi | `evaluate` richiede `selection.json` committato e invariato; popolazione primaria congelata prima dei provider secondari; target uniti solo alla fine |
| Integrità | un record o un artefatto alterato ferma il run e non viene sovrascritto. I campioni senza busta (scrittura interrotta) vengono rimossi e rigenerati con lo stesso seed |
| CP08 | dati solo da `load_research_market`; output dentro `data/forward` rifiutato |

**Artefatti** (in `data/experiments/E06-kronos-zero-shot-v1`, ignorata da Git):
- `preregistration.json`, `populations.json`, `timestral_check.json`, `budget.json`;
- `forecasts/<dataset>/<finestra>/<config>/<cutoff>.json|.npy`;
- `development_predictions.parquet`, `selection.json`;
- `populations/<dataset>/<finestra>/primary_population.json` e `replication_population.json`;
- `predictions.parquet`, `report.json`, `metrics.json`, `calibration.json`, `statistical_tests.json`, `manifest.json`,
  `COMPLETE.json`, `run-log.jsonl`.

`predictions.parquet` (R60) ha una riga per dataset × finestra × configurazione × cutoff × orizzonte, per **tutti** i
provider e anche per ETH. Contiene: ancora, rendimento previsto (mediana o punto), i 7 quantili (NaN dove il provider
ne ha meno), rendimento rispetto all'ancora e negoziabile, flag della popolazione primaria, `record_sha256` e
`samples_sha256`. Il benchmark del runtime è in `reports/e06/runtime_benchmark-*.json`.

**Preregistrazione da parte del coordinatore:**
1. porta `status` a `PREREGISTERED`;
2. sul commit finale del runner esegue
   `python -m crypto_decision_lab.kronos_experiment register --spec config/experiments/E06-kronos-zero-shot-v1.json --approved-by <nome>`;
3. committa `reports/e06/REGISTER.json` insieme alla specifica: quel commit è l'approvazione.

## 9. Test

| File | Contenuto | Esito |
|---|---|---|
| `tests/test_forecast_metrics.py` | t di Student e beta incompleta (contro scipy), normale inversa, MAE e skill con denominatore nullo, pinball, CRPS, coverage, Brier, PIT, HAC (lag 0, autocorrelazione), DM (miglioramento, direzione, varianza nulla o costante, campione insufficiente, serie autocorrelate, errore di primo tipo vicino al nominale), bootstrap (riproducibilità, blocchi, limiti, indefinito), Holm, MDE | 22 passed |
| `tests/test_kronos_experiment.py` | guardie (DRAFT, registro assente, non committato, diverso per specifica, esperimento o codice, lettura unica, fixture), ripresa con codice o runtime cambiati, ordine delle fasi, popolazioni ed embargo, seed, regola di parità, esiti, coerenza `run_config`/prosa, protocollo completo sintetico, ripresa al bit, record corrotto, file orfani, record scambiati tra candidati o spostati, digest di contesto, popolazione spostata, caduta dopo il report, parquet parziale, run concluso alterato, copertura di `predictions.parquet` e delle diagnostiche, replica ETH insufficiente o fallita, Holm a famiglia fissa, fallimenti primari e secondari, preflight, dipendenza mancante, pausa di budget e autorizzazione, tetto totale | 49 passed |
| Suite completa | regressione | §10 |

## 10. Regressione

`python -m pytest -q -p no:cacheprovider -rs` dopo R56–R64: **768 passed, 3 skipped (core, Windows, Python 3.14.0, 1734 s; i 3 skipped girano nel venv kronos: 39 passed, 1 skipped per scipy assente)**. Prima delle correzioni: 744 passed, 3 skipped. Nessuna regressione.

## 11. Per la preregistrazione

1. Revisione indipendente (`docs/REVIEWER-PROMPT-E06-PRE.md`) e risoluzione dei rilievi bloccanti.
2. Il coordinatore porta `status` a `PREREGISTERED`, registra sha256 (LF) della specifica e commit del runner nella
   riga E06 del backlog.
3. Su Sirio: venv con `timestral` alla revisione bloccata e PyTorch CUDA (già presente in `~/e06-bench`).

## 12. Revisione GPT-6.2 (2026-11-27): rilievi e correzioni

La prima revisione (`docs/REVIEW-INDEP-2026-11-27-gpt-6.2-E06-PRE.md`, esito BLOCKED) era solo statica: il revisore
non ha potuto clonare il repository. Tutti i rilievi sono stati verificati sul codice e risultano fondati.

| Rilievo | Gravità | Correzione | Prova |
|---|---|---|---|
| R56 ammissione non legata all'approvazione | HIGH | registro ufficiale committato e verificato (§8); byte della specifica letti una volta; percorso fixture separato. Trovato e corretto anche un difetto collegato: il percorso relativo della specifica era risolto rispetto alla cartella corrente invece che a `--repo-root` | `test_preregistered_status_without_the_official_register_is_refused`, `test_committed_register_must_match_spec_and_code`, `test_register_for_another_experiment_is_refused`, `test_spec_bytes_are_read_once`, `test_fixture_mode_accepts_only_fixture_markets_and_explicit_output` |
| R57 ripresa con codice o runtime diversi | HIGH | blocco di digest eseguibile e identità del runtime in `preregistration.json` | `test_resumption_with_changed_code_or_runtime_is_refused`, `test_committing_the_selection_does_not_change_the_executable_lock` |
| R58 report pubblicato prima della finalizzazione | HIGH | pubblicazione ordinata con `COMPLETE.json` per ultimo; verifica del manifest; ricostruzione dai record | `test_crash_after_the_report_is_recovered_not_reported_as_complete`, `test_partial_predictions_parquet_is_never_reused`, `test_altered_completed_run_is_refused` |
| R59 integrità del record ≠ identità della richiesta | HIGH | buste legate alla richiesta e all'identità del provider; digest del contesto; popolazioni legate | `test_swapped_records_between_candidates_are_refused`, `test_record_moved_to_another_cutoff_or_failure_moved_is_refused`, `test_record_whose_context_digest_does_not_match_the_data_is_refused`, `test_tampered_or_moved_primary_population_is_refused` |
| R60 output incompleti | MEDIUM | `predictions.parquet` completo; diagnostiche per ogni orizzonte; CRPS e Brier della baseline empirica (frequenza nel contesto e 0,5); esclusioni primarie nel report | `test_predictions_cover_every_provider_dataset_and_horizon` |
| R61 budget e preflight | MEDIUM | preflight prima delle previsioni (anche il controllo Timestral); `budget.json` con pausa e `authorize-budget`; snapshot GPU nel log; cache svuotata a ogni configurazione | `test_preflight_runs_before_any_forecast_and_cache_is_emptied_per_configuration`, `test_missing_dependency_stops_before_forecasting`, `test_budget_pause_and_coordinator_authorisation`, `test_total_cap_pauses_the_run` |
| R62 replica ETH senza minimi | MEDIUM | minimi 200/300 e soglia dell'1% anche per ETH; etichette INCONCLUSIVE e INVALID_SECONDARY | `test_replication_with_too_few_cutoffs_is_inconclusive`, `test_replication_failures_make_it_invalid_secondary` |
| R63 Holm su famiglie ridotte | MEDIUM | famiglie a dimensione fissa; un test mancante vale p = 1 ed è riportato come NOT_RUN | `test_holm_keeps_the_preregistered_family_size`, `test_invalid_secondary_provider_keeps_family_size_and_primary` |
| R64 capacità multivariata | LOW | regola speculare a quantili e campioni | `tests/test_forecast_provider.py::test_multivariate_capability_must_match_the_output` (fallisce senza la correzione) |

Restano da verificare in modo indipendente, con un clone eseguibile, le prove rimaste NOT_RUN nella prima revisione:
suite, equivalenza dei percorsi sul modello reale, snapshot ETH, comportamento CUDA con il tetto di memoria.
