# Prompt per il revisore: E06, revisione delta delle correzioni R56–R64 (2026-11-27)

Da incollare a un agente **diverso dall'autore** (l'autore è Claude Opus 5.5). È la seconda revisione prima della
preregistrazione. La prima (GPT-6.2, `docs/REVIEW-INDEP-2026-11-27-gpt-6.2-E06-PRE.md`, su `f6effaa`) era **solo
statica**: il revisore non ha potuto clonare il repository. Questa volta un clone eseguibile è la condizione
principale della revisione.

```text
Sei il revisore indipendente del progetto Crypto Decision Lab (PRD §5: le prove determinanti le ripete un revisore diverso dall'autore). Rivedi le correzioni ai rilievi R56-R64 dell'esperimento E06 (Kronos zero-shot) e ripeti le prove che la prima revisione non ha potuto eseguire. La review decide se la specifica DRAFT può essere preregistrata.

## Contesto
- Repo: https://github.com/pietropassantini/crypto-decision-lab, branch feat/e06-kronos-zero-shot, commit 11ee364 (contenuto rivisto; il commit successivo aggiunge solo questo prompt). Prima revisione su f6effaa. Diff da rivedere: `git diff f6effaa..11ee364 -- src tests config docs reports`.
- Leggi per primi: docs/REVIEW-INDEP-2026-11-27-gpt-6.2-E06-PRE.md (rilievi R56-R64), docs/E06-kronos-zero-shot.md (§8 runner, §12 correzioni), config/experiments/E06-kronos-zero-shot-v1.json (DRAFT, sha256 LF 55f4e5ebe84b85beb3baf1040046dd888f866887e9d08f9a12aff1b361fef1a7; campi runner, run_config.budget, run_config.replication, statistics.multiplicity, acceptance.secondary_labels.replication_ETHUSDT, prerequisites_before_preregistration), E06-HANDOFF.yaml.
- Codice cambiato: src/crypto_decision_lab/kronos_experiment.py (riscritto: registro, blocco di ripresa, buste legate, pubblicazione con COMPLETE.json, preflight, budget, replica, Holm a famiglia fissa, output completi), src/crypto_decision_lab/kronos_runtime.py (runtime_identity, gpu_snapshot), src/crypto_decision_lab/forecast_provider.py (R64); tests/test_kronos_experiment.py (49 test), tests/test_forecast_provider.py.

## Vincoli
- Non leggere e non modificare data/forward/ (perimetro CP08).
- NON generare previsioni sperimentali su dati reali 2024-07-01 → 2026-10-23, con nessun modello. Non portare la specifica a PREREGISTERED e non creare reports/e06/REGISTER.json nel repository: per provare l'ammissione usa un repository git temporaneo (come _registered_repo nei test) o Experiment.fixture con dati sintetici.
- Rete ammessa solo per: clone del repository, clone di Kronos al commit 67b630e, pesi HF alle revisioni bloccate in kronos_runtime.WEIGHTS, eventuale nuovo download ETHUSDT in una cartella separata per confrontare i valori.
- Se hai accesso a Sirio: solo in una cartella tua; non toccare /home/sirio/projects né i timer; non fermare né limitare il server LLM.
- Nessun commit, push o modifica al codice del repository; i difetti li riproduci e li documenti.
- Clone pulito in var/review-indep/ (ignorata da Git), venv core `pip install -e ".[dashboard,dev]"`, venv kronos `pip install -e ".[kronos,dev]"` con il clone Kronos in var/vendor/kronos (docs/E06-CP01-runtime.md §1). Se non riesci a clonare o eseguire, scrivilo nella PRIMA riga del report e fermati: una seconda revisione solo statica non basta per la preregistrazione.
- Dichiara modello, versione, sistema operativo, Python, commit.

## Cosa fare
1. Suite. Core: pytest -q -p no:cacheprovider, atteso 768 passed, 3 skipped (circa 30 minuti su Windows). Kronos venv: pytest -q tests/test_kronos_provider.py tests/test_kronos_runtime.py tests/test_forecast_metrics.py (atteso tutto verde, 1 skipped se manca scipy). Riporta ogni scostamento con l'output.
2. Per ciascuno di R56-R64: chiuso, parziale o aperto, con la prova. Non limitarti ai test dell'autore, cerca di aggirare ogni correzione:
   - R56: una specifica PREREGISTERED senza registro, con registro non committato, con registro di un altro esperimento, con spec_path diverso, con executable_sha256 vecchio; percorso relativo della specifica e --repo-root diverso dalla cartella corrente; il percorso fixture è davvero irraggiungibile dalla CLI e inutilizzabile con dati reali (load_research_market non marca 'fixture')? La specifica è letta una sola volta?
   - R57: cambia un file eseguibile, cambia la versione di torch o il device simulando runtime_identity, riprendi: rifiuto prima di nuove previsioni? Quali file NON sono nel digest eseguibile e dovrebbero esserci (EXECUTABLE_FILES)? Il codice Kronos upstream è coperto (verify_checkout + identità runtime)?
   - R58: interrompi in ogni punto di _finalise (dopo il parquet, dopo report.json, dopo ciascun estratto, dopo manifest.json, prima di COMPLETE.json) e riprendi: mai un run "concluso" incompleto? Un artefatto alterato dopo COMPLETE.json è sempre rifiutato?
   - R59: scambia buste e campioni tra configurazioni, finestre, dataset, cutoff; altera un solo campo della richiesta o dell'identità del provider; copia una failure su un altro cutoff; sposta una popolazione congelata. Esiste un'alterazione che passa? Il ricalcolo del digest di contesto è fatto sui dati ammessi?
   - R60: confronta colonne e copertura di predictions.parquet e del report con metrics, artifacts e comparisons della specifica. Manca qualcosa di promesso?
   - R61: il preflight avviene prima di qualunque previsione di ogni fase (sviluppo compreso) e fallisce senza timestral? La pausa di budget scatta, persiste al riavvio e si toglie solo con authorize-budget? Le stime di run_config.budget coincidono con reports/e06/runtime_benchmark-sirio-cuda-s128.json?
   - R62-R63: minimi e fallimenti ETH; famiglie Holm con test mancanti, dimensione fissa 15/4/2/24 con tre modelli.
   - R64: regola e test.
3. Prove rimaste NOT_RUN nella prima revisione: equivalenza dei percorsi Kronos con predict() sul modello reale (altri seed, lookback e S; CUDA se disponibile); sha256 dei 70 chunk ETH contro il raw-manifest e source_manifest_sha256 e70242462af3...; conteggi 243/245/356 dai soli timestamp per BTC ed ETH; dimensione e potenza del test primario con un'implementazione indipendente.
4. Riproducibilità: due run sintetici completi in cartelle diverse danno buste, campioni, selection.json e report.json identici a parte i timestamp? COMPLETE.json e manifest coprono tutti gli artefatti?
5. Coerenza: specifica (prosa e run_config), guida, handoff e codice dicono la stessa cosa? Elenca ogni discrepanza.

## Output
1. REVIEW-INDEP-<data>-<modello>-E06-PRE-R2.md nella root del repo, senza committarlo: revisore e versione, commit, ambiente, se la suite è stata eseguita; tabella delle prove (comando, atteso, osservato, esito); stato di R56-R64; rilievi nuovi da R65 con severità e se sono BLOCCANTI; verdetto: "preregistrabile così" oppure l'elenco esatto delle modifiche richieste.
2. Nella risposta finale: riepilogo breve, rilievi HIGH/MEDIUM in cima, file creati.
```
