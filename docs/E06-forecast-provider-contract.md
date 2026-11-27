# E06-KRONOS-ZS — CP-E06.2 Contratto Forecast Provider

**Data:** 2026-11-27 · **Autore:** Claude Opus 5.5 · **Branch:** `feat/e06-kronos-zero-shot`
**Moduli:** `forecast_provider.py` (contratto, solo numpy/pandas), `kronos_provider.py`, `timestral_provider.py`,
`forecast_baselines.py`. Nessun modulo esistente modificato: `canonical.py`, `forecast_*.py` e gli artefatti S02
restano invariati.

## 1. Flusso

```
load_research_market(dataset_id)        # unico accesso ai dati: catalogo + guardie CP08 + checksum
        │ frame (open time UTC), excluded (anomalie del snapshot)
        ▼
prepare_context(frame, ForecastRequest)  # taglia [T−L, T) PRIMA di ogni controllo; fallisce, non corregge
        │ Context: L barre, anchor, input_sha256
        ▼
provider.forecast(context)               # Kronos | Timestral (archivio/live) | baseline
        │ ForecastResult (validato da validate_result)
        ▼
result_to_record / verify_record         # JSON canonico con record_sha256; campioni in sidecar con samples_sha256
```

## 2. Semantica temporale

| Elemento | Definizione |
|---|---|
| Indice delle barre | open time UTC, allineato all'ora |
| Cutoff T | `ForecastRequest.cutoff`, UTC e allineato all'ora (naive o non allineato → errore) |
| Contesto | le `lookback` barre con open in [T − L h, T); l'ultima chiude a T |
| Ancora | close della barra T − 1h |
| Passo h (1..H) | close della barra con open T + (h−1)h; osservabile a T + h (`target_observable_times`) |
| Disponibilità | `data_available_at_utc` = T (tutti gli input esistono); `available_at_utc` = max(T, `generated_at_utc`) |

Coincide con `freeze.generate_windows`, `canonical.target_timestamp` e `decision_contract`: ingresso all'open
della barra T, dopo la decisione. La classificazione "prospettica" di una previsione (E06-P1) userà
`generated_at_utc` contro T e non fa parte di questo checkpoint.

### Regole di `prepare_context` (sempre errore, mai warning)

| Caso | Eccezione |
|---|---|
| Storia insufficiente prima di T | `InsufficientContextError` |
| Barra mancante nel contesto (nessun fill, nessuna interpolazione) | `ContextGapError` |
| Timestamp duplicati nel contesto | `ContextGapError` |
| Barra marcata come anomalia dallo snapshot (`excluded`) | `ContextGapError` |
| `close_time` ≥ T (barra non chiusa) | `ContextGapError` |
| Colonne mancanti, indice naive, valori non finiti, prezzi ≤ 0, geometria high/low incoerente, volume < 0 | `ForecastContractError` |

Le righe con open ≥ T non vengono mai lette: il test di causalità altera prezzi e volumi futuri, anche con NaN, e
verifica contesto, digest e previsioni identici.

I target sono fuori dal contratto del provider: il runner (CP-E06.4) li associa solo dopo la previsione e scarta un
cutoff se una barra target manca o è anomala. È la stessa regola di `freeze.generate_windows` (finestra valida
solo se contesto e target sono interamente reali e normali), applicata e registrata come esclusione e non
imputata.

## 3. Capacità e risultato

Un provider dichiara ciò che può restituire (`Capability`); `validate_result` rifiuta sia l'assenza di un output
dichiarato sia la presenza di uno non dichiarato.

| Provider | point | quantiles | samples | multivariate | point_kind | quantile_source |
|---|---|---|---|---|---|---|
| `kronos` | ✓ | ✓ (livelli della richiesta) | ✓ [S, H, 6] | ✓ OHLCV+amount medi | `mean_of_samples` | `empirical_samples` |
| `timestral` archivio/live | ✓ | ✓ 0,1/0,5/0,9 | — | — | `median` | `model` |
| `random_walk` | ✓ | — | — | — | `last_close` | — |
| `momentum` | ✓ | — | — | — | `drift_extrapolation` | — |
| `empirical_returns` | ✓ | ✓ | — | — | `median` | `model` |

Campi di provenienza di ogni risultato: `provider` (`provider_id`, `model_id`, `model_revision`, tokenizer e commit
Kronos se applicabili), `config_sha256` (tutto ciò che cambia la previsione tranne seed e cutoff), `input_sha256`
(digest di timestamp, colonne e valori del contesto), `sampling` (S, T, top_k, top_p, seed), `runtime` (device,
secondi), `diagnostics`.

Regole sui quantili: livelli strettamente crescenti in (0, 1); valori non decrescenti tra livelli (incrocio →
errore); quantili `empirical_samples` ricalcolati dai campioni con `numpy.quantile(method="linear")` e confrontati
(tolleranza 1e-9). Quantili empirici senza i campioni da cui derivano sono rifiutati: **nessuna distribuzione si
ricostruisce da una previsione puntuale.**

`sample_statistics` restituisce per orizzonte: media e mediana del prezzo, rendimento atteso e mediano, deviazione
standard dei rendimenti, `prob_up_empirical` / `prob_down_empirical`, quantili dei rendimenti e ampiezze degli
intervalli centrali (0,05–0,95, 0,10–0,90, 0,25–0,75). I nomi `*_empirical` indicano frequenze tra i campioni, non
probabilità calibrate.

## 4. Kronos: percorsi campionati

`KronosPredictor.predict` media i percorsi (`np.mean(preds, axis=1)`). L'adapter chiama `predictor.generate` con il
contesto normalizzato **replicato S volte nel batch e `sample_count=1`**. In `auto_regressive_inference` il tensore
risultante è identico a quello costruito con `sample_count=S`, quindi tokenizzazione, logit ed estrazioni
`torch.multinomial` coincidono, e la media finale avviene su un asse di dimensione 1. Codice Kronos non modificato.

Prova (`test_paths_mean_equals_upstream_predict`, Kronos-mini reale, CPU, seed 11, S=4): la media dei percorsi
estratti coincide con l'output di `predict(sample_count=4)` sulle 6 colonne (rtol 1e-6), e le feature di calendario
coincidono con `calc_time_stamps` upstream.

Altre regole:
- seed obbligatorio (`seed_everything` prima di ogni previsione);
- `lookback > max_context` rifiutato, mai troncato (mini 2048, small/base 512);
- `input_mode`: `ohlcv` (amount dai dati, oppure approssimazione esplicita `volume × media(OHLC)` con
  `amount_policy="approximate"`, registrata in `diagnostics.amount_source`), `ohlc` (volume e amount zero, il
  protocollo del paper per le crypto), `close_only` (O=H=L=C, per l'ablazione H3);
- diagnostica per previsione: frazione di contesto tagliata a ±5σ e frequenza di barre campionate con geometria
  incoerente (CP-E06.1 §6).

## 5. Timestral

- **Archivio** (`TimestralArchiveProvider`, S02-CP06A-v2, nessuna inferenza): config verificata contro i pin
  (modello, revisione `9874d252…`, L=168, H=24, digest di snapshot e finestre); per ogni finestra controlla
  `forecast_sha256`, la provenienza, i timestamp dei target e che l'ancora archiviata (float32) coincida con
  l'ancora del contesto E06 (rtol 1e-6). La colonna `actual` non viene mai letta (test dedicato).
  **Le 100 finestre riusate da S02-CP02 non hanno revisione registrata**: rifiutate per default, ammesse solo con
  `allow_unpinned_revision=True` e marcate `revision_pinned: false`.
- **Live** (`TimestralLiveProvider`): stessa chiamata di S02 (`forecast(close float32, prediction_length)`), alla
  revisione bloccata, per lookback diversi da 168.

Sull'archivio reale: 2053 cutoff, tutti alle 00:00 UTC; la finestra del 2021-01-09 (pre-cutoff del pretraining,
nessun target letto) ha ancora identica a quella del catalogo, mentre quella del 2021-01-08 (riusata da CP02) viene
rifiutata.

## 6. Serializzazione e integrità

- `result_to_record`: JSON canonico (chiavi ordinate, `allow_nan=False`) con `record_sha256` sul contenuto.
- I campioni sono referenziati da `samples_shape` e `samples_sha256`: inline solo su richiesta, altrimenti in un file
  sidecar del runner (CP-E06.4), verificato da `verify_record(record, samples=...)`.
- `result_from_record` verifica i digest e rivalida; senza sidecar il risultato resta utilizzabile per le metriche
  puntuali e a quantili ed è marcato `samples_not_loaded`.

## 7. Isolamento CP08

- `load_research_market` è l'unico ingresso ai dati: chiama `dataset_catalog.load_market` (guardie di ruolo,
  percorso `data/forward`, provenienza e alias per digest) e restituisce le anomalie dello snapshot come `excluded`.
- I provider ricevono frame, non percorsi. L'unico percorso letto da un provider, l'archivio Timestral, passa da
  `guard_research_path`.
- Test: dataset riservato rifiutato; voce `research` che punta a `data/forward` rifiutata; archivio sotto
  `data/forward` rifiutato.

## 8. Decisioni aperte per CP-E06.3

| # | Tema | Fatto | Opzioni |
|---|---|---|---|
| D7 | `amount` per Kronos `ohlcv` | `load_market` scarta `quote_volume` (normalizza a OHLCV) | (a) approssimazione esplicita `volume × media(OHLC)` (= upstream); (b) lettore E06 che aggiunge `quote_volume` dai chunk verificati dopo l'ammissione; (c) solo modalità `ohlc` come nel paper |
| D8 | Finestre Timestral senza revisione | 100 su 2053, di cui 41 con cutoff dal 2024-07-01 | escluderle dal confronto con Timestral, oppure inferenza live alla revisione bloccata su quei cutoff |
| D5 (aperta) | Timestral archivio vs live | archivio disponibile solo a L=168 | come proposto nell'audit |

## 9. Test

| File | Contenuto | Esito |
|---|---|---|
| `tests/test_forecast_provider.py` | richiesta, causalità, gap, insufficienza, duplicati, anomalie, barra non chiusa, schema, output non valido, quantili, statistiche, serializzazione, hash, baseline, CP08 | 43 passed |
| `tests/test_kronos_provider.py` | modello finto (forme, replica del batch, timestamp, seed, troncamento, modalità di input, causalità, output non valido) + Kronos-mini reale (equivalenza con `predict`, riproducibilità, causalità) | 9 passed + 2 skipped nel core; 11 passed nel venv `kronos` |
| `tests/test_timestral_provider.py` | archivio (colonne lette, manomissione, ancora, revisione, pin, percorso forward), live, archivio reale | 8 passed |
| Suite completa | regressione | §10 |

## 10. Regressione

`python -m pytest -q -p no:cacheprovider` (core, Windows, Python 3.14.0): **689 passed, 3 skipped** in 731 s. 623 test preesistenti (come in CP-E06.0) + 69 nuovi di E06; i 3 skipped sono i test con il modello reale, eseguiti nel venv `kronos` (§9). Nessuna regressione.
