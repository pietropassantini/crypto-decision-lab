# E06 — Kronos Zero-Shot Forecasting

**Stato:** specifica `config/experiments/E06-kronos-zero-shot-v1.json` in **DRAFT** —
**WAITING_COORDINATOR_APPROVAL**. Nessuna previsione su dati reali di sviluppo, validazione o conferma è stata
generata.
**Branch:** `feat/e06-kronos-zero-shot` · **Autore:** Claude Opus 5.5 · **Data:** 2026-11-27

Obiettivo: scoprire se Kronos prevede BTCUSDT zero-shot meglio di baseline semplici, non dimostrarlo. Un REJECTED o
un INCONCLUSIVE ben motivati sono esiti validi.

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
| CP-E06.2 | Contratto Forecast Provider | PASS (soggetto a revisione indipendente) | `docs/E06-forecast-provider-contract.md` |
| CP-E06.3 | Specifica DRAFT | **WAITING_COORDINATOR_APPROVAL** | questo documento, specifica |
| CP-E06.4 | Runner | TODO (implementazione e test sintetici ammessi prima dell'approvazione) | — |
| CP-E06.5 | Esecuzione storica | BLOCKED: approvazione e preregistrazione | — |
| CP-E06.6 | Protocollo prospettico E06-P1 | TODO | — |
| CP-E06.7 | Dashboard e contratto delle feature | TODO | — |
| CP-E06.8 | Revisione indipendente | TODO | — |

## 2. Decisioni

| # | Decisione | Stato |
|---|---|---|
| D1 | Clone Kronos bloccato al commit `67b630e`, tree verificato | APPROVATA |
| D2 | ETHUSDT da API pubblica con `sync` + `freeze` | APPROVATA, da eseguire (PRE-ETH) |
| D3 | GPU su Sirio | APPROVATA |
| D5 | Due confronti: controllato a L=168 (Kronos mini/small/base vs Timestral, stessi cutoff, target e orizzonti) e operativo (configurazioni scelte sul solo sviluppo); 168 aggiunto ai lookback candidati | APPROVATA |
| D7 | `amount` = `quote_volume` reale dai chunk verificati; approssimazione solo diagnostica | APPROVATA, **implementata** (§5) |
| D8 | Finestre Timestral senza revisione ricalcolate alla revisione bloccata, in artefatti E06 separati | APPROVATA, procedura nella specifica |
| **D4** | Finestre temporali | **APERTA**: §3 |
| **D6** | Cadenza dei cutoff | **APERTA**: §4 |

## 3. D4 — Finestre (aperta)

| Alternativa | Contenuto | Cutoff |
|---|---|---|
| **A (raccomandata)** | sviluppo 2024-07-01→2025-03-01, validazione 2025-03-01→2025-11-01, conferma 2025-11-01→2026-10-23, embargo 24 h | 243 / 245 / 356 |
| B | sviluppo nel periodo di pretraining (2021-02→2024-06), validazione e conferma dopo | 1087 / … |
| C | sviluppo 2024-07→2025-03 e un'unica conferma 2025-03→2026-10 | 243 / 601 |
| D | sviluppo corto 2024-07→2024-11, validazione 2024-11→2025-09, conferma 2025-09→2026-10 | ~120 / … |

**Raccomandazione A.** Tutto ciò che decide l'esito resta dopo il cutoff di pretraining dichiarato (giugno 2024) e si
mantiene il protocollo a tre fasi del repository.
- **B:** selezionerebbe su dati che Kronos ha probabilmente memorizzato. Modelli e contesti più grandi potrebbero
  vincere la selezione per memorizzazione, con un bias non misurabile.
- **C:** ha più potenza su un solo test ma perde la replica interna.
- **D:** rende rumorosa la selezione tra 12 candidati.

**Conseguenze scientifiche.** L'evidenza è "post-cutoff dichiarato", non indipendente. I campioni sono piccoli e
INCONCLUSIVE è plausibile.

**Conseguenze computazionali.** Sviluppo 11,7 h GPU con A, circa 52 h con B.

## 4. D6 — Cadenza dei cutoff (aperta)

| Alternativa | Osservazioni | Sovrapposizione dei target | Costo |
|---|---|---|---|
| **A (raccomandata)** una al giorno alle 00:00 UTC | 243/245/356 | nessuna | 17–58 h GPU |
| B quattro al giorno (00, 06, 12, 18) | ×4 | h=24 sovrapposto di 18 h, h=8 in parte | ×4 (68–232 h, oltre il tetto) |
| C oraria | ×24 | forte a ogni h > 1 | impraticabile su una RTX 3060 |
| D una al giorno a un'ora estratta con seed fisso | come A | nessuna | come A + tutto Timestral da ricalcolare |

**Raccomandazione A.**
- I target a 24 h non si sovrappongono.
- I cutoff coincidono con l'archivio Timestral, che serve al confronto controllato D5 senza nuova inferenza salvo le
  41 finestre senza revisione.
- È l'ora di decisione di E05.
- B e C aggiungono osservazioni molto correlate a h=24: il campione effettivo cresce molto meno del conteggio,
  mentre il costo cresce di 4 o 24 volte.

**Conseguenza.** Nulla si può dire sulle altre ore del giorno (minaccia dichiarata).

## 5. D7 implementata: `amount` reale

`load_research_market(dataset_id, include_amount=True)` funziona così:
1. ammette il dataset con `load_market`, cioè guardie CP08 e checksum;
2. rilegge gli stessi chunk elencati dal manifest ammesso, verificando che il suo `source_manifest_sha256` sia
   quello ammesso;
3. per ogni percorso applica la guardia `data/forward` e la regola di sicurezza dei percorsi del loader, e verifica
   lo sha256 di ogni chunk (obbligatorio);
4. aggiunge `quote_volume` come `amount` solo se timestamp e OHLCV riletti coincidono esattamente con il frame
   ammesso.

La cache del loader non viene modificata.

| Prova | Esito |
|---|---|
| 6 test nuovi: successo, cache intatta, manifest diverso, chunk manomesso dopo l'ammissione, OHLCV diverso, righe diverse, `quote_volume` negativo, chunk nell'archivio forward | 49 passed in `tests/test_forecast_provider.py` |
| Snapshot reale `BTCUSDT-1h-raw-v1` | 70 chunk verificati, 50.906 righe identiche al frame ammesso, `amount` finito e ≥ 0, 19 anomalie escluse |
| Suite completa | §9 |

## 6. Disegno dell'esperimento

**Metrica primaria (una sola).** Skill MAE contro il random walk all'orizzonte di 24 h:
`skill = 1 − mean|e_Kronos| / mean|e_RW|`.
- Gli errori sono in unità di rendimento rispetto all'ancora.
- Il punto Kronos è la **mediana** dei 128 percorsi.

| Elemento | Scelta |
|---|---|
| Baseline primaria | random walk (ultimo close) |
| Soglia di rilevanza pratica | δ = 0,02 (2% di MAE in meno) |
| Test | Diebold-Mariano unilaterale, HAC Newey-West (lag `floor(4(n/100)^(2/9))`), correzione Harvey-Leybourne-Newbold |
| Intervalli | stationary bootstrap, blocco medio 7 cutoff, B = 10.000, seed 20261127 |
| α | 0,05; test primario unico, nessuna correzione |
| Numerosità minima | sviluppo 200, validazione 200, conferma 300 cutoff validi comuni |

**Selezione (solo sviluppo).**
- Candidati: 12 configurazioni, cioè mini/small/base × L ∈ {128, 168, 256, 512}, modalità `ohlcv` con `amount`
  reale, S = 128.
- Vince la skill più alta a h=24. In caso di parità (differenza < 0,001) vince il modello più piccolo, poi il
  lookback più corto.
- `selection.json` è committato prima di generare qualunque previsione di validazione o conferma, insieme alla
  stima della minima differenza rilevabile ricavata dal solo sviluppo.

**Numero di campioni S = 128.**
- L'errore standard Monte Carlo della mediana è circa 1,25 σ/√S, cioè circa 0,32 punti di rendimento a 24 h.
- Questo rumore gonfia la MAE di Kronos di circa lo 0,6%: un bias contro Kronos, quindi conservativo.
- Con S = 64 il bias sarebbe dell'1,2%, vicino alla soglia del 2%. S = 256 raddoppia il costo per guadagnare lo
  0,3%.
- Con S = 128 restano circa 6 percorsi in ciascuna coda del 5%.

**Criteri di accettazione ed esiti.**

| Esito | Regola |
|---|---|
| INVALID | violazione di integrità o protocollo: digest, pin, device, isolamento CP08, oltre l'1% di cutoff falliti in una finestra, previsioni di valutazione generate prima del commit della selezione |
| CANDIDATE | validazione superata (skill ≥ 0,02 **e** p < 0,05) **e** conferma superata (skill > 0 **e** p < 0,05). Non autorizza paper o live trading |
| REJECTED | validazione non superata **e** limite superiore unilaterale 95% della skill di validazione < 0,02: un miglioramento rilevante è escluso |
| INCONCLUSIVE | campione insufficiente; oppure validazione non superata senza escludere un miglioramento rilevante; oppure validazione superata e conferma no |

Validazione e conferma sono valutate una volta ciascuna, sempre entrambe.

**Analisi secondarie preregistrate** (etichette proprie, non cambiano l'esito; correzione Holm per famiglia):

| Famiglia | Contenuto | Test |
|---|---|---|
| S1 operativo (D5) | Kronos selezionato vs random walk, momentum (24 h), rendimenti empirici, Timestral × orizzonti 1/4/8/24 | 15 |
| S2 = H2 | pinball contro i rendimenti empirici; copertura 80% in [0,75; 0,85] e 90% in [0,85; 0,95] → SUPPORTED / MIXED / NOT_SUPPORTED | 4 |
| S3 = H3 | stesso modello, revisione, lookback, cutoff e seed: `ohlcv` vs `close_only` e `ohlc` vs `close_only` → OHLCV_BETTER / CLOSE_ONLY_BETTER / NO_DIFFERENCE | 2 |
| S4 controllato (D5) | Kronos mini/small/base a L=168 vs Timestral L=168, MAE mediana contro mediana e pinball sui quantili comuni {0,1; 0,5; 0,9} | 24 |
| Replica | configurazione congelata su ETHUSDT, stesse finestre → REPLICATED / NOT_REPLICATED / NOT_RUN | 1 |

**Regole trasversali.**
- **Cutoff comuni:** ogni confronto usa esattamente gli stessi cutoff. Un cutoff è valido se le 512 barre di
  contesto (il lookback più lungo) e le 24 barre target esistono e non sono anomale.
- **Mediane con mediane** per la MAE; random walk e momentum sono previsioni puntuali e restano tali.
- **Quantili comuni** per la pinball: {0,1; 0,5; 0,9} con Timestral, tutti i 7 livelli tra Kronos e rendimenti
  empirici.
- **OHLC incoerenti:** target ed errori usano solo il close. La frequenza di barre campionate con geometria
  incoerente è registrata e riassunta, senza correzioni. Un close non finito o non positivo rende la previsione
  non valida.
- **Errori dei provider:** il cutoff esce da tutti i confronti di quella finestra ed è elencato nel report. Oltre
  l'1% dei cutoff di una finestra l'esito è INVALID. Nessuna imputazione, nessun nuovo seed.
- **Rendimento rispetto all'ancora e rendimento negoziabile:**
  - le metriche usano `r_anchor(h) = close(T+h−1)/close(T−1) − 1`;
  - `r_trade(h) = open(T+h)/open(T) − 1` (ingresso al primo prezzo dopo la decisione, come in `decision_contract`)
    è solo diagnostico;
  - ogni affermazione sul trading richiede E07.
- **Timestral (D8):**
  - le finestre con revisione verificata vengono dall'archivio;
  - le 41 finestre senza revisione (cutoff dal 2024-07-01) vengono ricalcolate in artefatti E06 separati;
  - prima, il ricalcolo deve riprodurre 10 finestre bloccate del 2021 entro un errore relativo di 1e-5,
    altrimenti si ricalcola tutto Timestral per non mescolare due pipeline;
  - le revisioni non verificate non entrano mai in un confronto.

**Analisi esplorative** (etichettate, mai criteri):
- regimi definiti solo con dati precedenti al cutoff (terzili del rendimento a 30 giorni, volatilità a 30 giorni
  sopra o sotto la mediana di sviluppo);
- finestra retrospettiva contaminata 2021-02→2024-06;
- errore per ora e per orizzonte;
- media contro mediana dei percorsi;
- `amount` approssimato contro `amount` reale.

## 7. Contaminazione e altre minacce

- **Pretraining.** Dati fino a giugno 2024, compresi Binance crypto e perpetual orari dal 2021-01-31 (paper,
  Tabella 13). Le finestre partono tutte dopo, ma la separazione è dichiarata dagli autori e non verificabile. Solo
  E06-P1 dà evidenza pulita.
- **Scelta del checkpoint.** Il periodo di test del paper parte da luglio 2024 e comprende coppie spot Binance: i
  pesi pubblicati possono essere stati scelti conoscendo quel periodo.
- **Storico già osservato.** 2024-07→2026-10 è stato usato da E01–E05 e da S02 (Timestral su ogni finestra
  giornaliera).
- **Potenza bassa.** INCONCLUSIVE è probabile; la minima differenza rilevabile stimata sullo sviluppo lo rende
  esplicito prima della validazione.
- **Altri limiti.** Un'unica ora di cutoff, un solo asset primario, rumore Monte Carlo a sfavore di Kronos,
  contesto troncato a ±5σ dal modello.

## 8. Budget su Sirio (RTX 3060, S = 128)

| Fase | Ore GPU |
|---|---|
| Sviluppo, 12 candidati × 243 cutoff (173,5 s per cutoff) | 11,7 |
| Configurazione selezionata su validazione + conferma (601) | da 0,15 (mini-128) a 10,5 (base-512) |
| H3, due modalità in più | da 0,3 a 20,9 |
| D5 controllato, tre modelli a L=168 | 4,5 |
| Replica ETHUSDT | da 0,15 a 10,5 |
| **Totale preregistrato** | **circa 17–58** (tetto 72) |
| Retrospettiva esplorativa (1087 cutoff) | da 0,3 a 18,9 (tetto 20, per ultima) |
| Timestral su CPU (41 + 10 finestre) | meno di 1 minuto |

- Una fase che supera 1,5 volte la stima viene sospesa e riportata, senza cambiare il protocollo.
- La VRAM allocata resta sotto 3,7 GB, ma la cache di PyTorch arriva a riservarne 11,7: il runner svuota la cache
  tra le configurazioni e limita la frazione di memoria del processo.
- Un eventuale server LLM va fermato o limitato dall'operatore durante il run.

## 9. Regressione dopo D7

`python -m pytest -q -p no:cacheprovider` (core, Windows, Python 3.14.0) dopo D7: **695 passed, 3 skipped** in 832 s (689 di CP-E06.2 + 6 nuovi su `quote_volume`; i 3 skipped girano nel venv `kronos`, dove `tests/test_kronos_provider.py` e `tests/test_kronos_runtime.py` danno 18 passed). Nessuna regressione.

## 10. Prerequisiti alla preregistrazione

1. Decisioni D4 e D6 del coordinatore.
2. PRE-ETH: snapshot `ETHUSDT-1h-raw-v1` costruito, controllato, catalogato, sha256 nella specifica.
3. PRE-RUNNER: runner CP-E06.4 committato con test sintetici; commit registrato.
4. Revisione indipendente della bozza (raccomandata).
5. Il coordinatore porta `status` a `PREREGISTERED` e registra sha256 (LF) e commit del runner nel backlog.
