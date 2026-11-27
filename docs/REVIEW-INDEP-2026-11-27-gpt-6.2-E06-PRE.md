# REVIEW-INDEP — E06-PRE

**LIMITAZIONE:** revisione statica parziale tramite GitHub, non un clone eseguibile. Il tentativo `git ls-remote https://github.com/pietropassantini/crypto-decision-lab.git refs/heads/feat/e06-kronos-zero-shot` è fallito per DNS (`Could not resolve host: github.com`). Nessuna suite del repository, nessun modello reale, nessuna previsione sperimentale eseguiti dal revisore.

- Data: 2026-11-27
- Revisore: GPT-6.2, versione/build ulteriore non esposta; diverso da Claude Opus 5.5.
- Commit del contenuto esaminato: `f6effaa`; prompt del revisore letto a `363227f`; base dichiarata `9899f87`.
- Ambiente dei soli calcoli sintetici indipendenti: Linux 6.18.57 x86_64, Python 3.13.5, NumPy 2.3.5, SciPy 1.17.0.
- Verdetto: **BLOCKED — non preregistrabile ancora**. I rilievi sono statici, non riproduzioni end-to-end.
- Nessuna modifica a GitHub, Sirio o CP08. Nessuna lettura di data/forward, nessun download di dati di mercato.

## Rilievi

### R56 — HIGH, BLOCCANTE — ammissione della specifica non ancorata all'approvazione

`kronos_experiment.py:75–88, 584–599, 621–635`. `load_spec` controlla schema, stringa di stato e presenza di run_config; `preregistration()` al primo avvio crea un sigillo basato sulla specifica fornita. Non verifica la corrispondenza con lo SHA ufficiale del backlog né l'autorizzazione registrata, benché CP-E06.5.0 lo richieda. Inoltre lettura JSON e hash avvengono in due letture distinte.

Riproduzione proposta (solo fixture): duplicare la DRAFT in temporanea, cambiare stato e un parametro, senza registrare nulla nel backlog; verificare che la guardia rifiuti prima di accedere al loader o creare output. Attualmente il percorso statico indica che l'ammissione iniziale passa.

Correzione: vincolare la produzione a una registrazione ufficiale versionata, con digest canonico, identità esperimento e revisione eseguibile approvata. Leggere i byte una volta e derivare JSON e hash da essi. Conservare un percorso fixture esplicito e separato, non disponibile dalla CLI produttiva.

### R57 — HIGH, BLOCCANTE — ripresa con codice o runtime differente

`kronos_experiment.py:621–635, 791–803, 985–995`; `kronos_runtime.py:112–125, 153–180, 192–229`. Il commit del runner è scritto al primo avvio ma non confrontato alla ripresa. Il report registra HEAD corrente, non necessariamente il codice che ha generato tutti i record. La versione effettiva di PyTorch/CUDA e il dispositivo fisico non sono verificati contro un lock sperimentale. Il pin dei pesi e del checkout upstream è un elemento positivo ma non risolve questo problema.

Riproduzione proposta: iniziare un run sintetico, interromperlo, cambiare una funzione del runner/provider o l'identità del runtime, riprendere con stessa spec. Richiedere rifiuto prima di nuove previsioni. Consentire il commit di selection.json senza cambiare la revisione eseguibile: verificare i digest dell'insieme dei file eseguibili e del lock, non semplicemente l'uguaglianza di HEAD.

### R58 — HIGH, BLOCCANTE — report pubblicato prima della finalizzazione

`kronos_experiment.py:801–803, 985–1015`. `report.json` viene scritto prima degli estratti e del manifest; evaluate restituisce subito il report se esiste. Una caduta dopo la scrittura del report lascia un run apparentemente concluso ma incompleto. `predictions.parquet` è scritto direttamente e riusato se presente, anche dopo un'interruzione a metà scrittura. Un report già esistente viene restituito senza verificare il manifest dei risultati.

Riproduzione proposta: iniettare una caduta dopo la pubblicazione del report e prima di metrics.json/manifest.json; riavviare. Iniettare anche una scrittura parziale di predictions.parquet. Verificare rigenerazione controllata o rifiuto, mai successo con un artefatto incompleto.

Correzione: pubblicazione transazionale con marker di completamento scritto per ultimo; estratti e parquet atomici, verifica dei digest e recupero idempotente; rifiuto delle evidenze alterate.

### R59 — HIGH, BLOCCANTE — integrità del record non equivale a identità della richiesta

`kronos_experiment.py:334–373, 400–419, 475–506`; `forecast_provider.py:448–484`. `RecordStore.get` verifica l'hash interno e quello dei campioni ma non lega il record al percorso logico (dataset, finestra, configurazione, cutoff) o alla richiesta attesa. `run_forecasts` riusa qualsiasi record presente e `score` confronta l'ancora, non il digest del contesto né la configurazione. Un record e sidecar validi scambiati tra due candidati sullo stesso cutoff possono quindi avere hash e ancora validi ma essere attribuiti al candidato sbagliato. Il medesimo problema vale per i record FAILED non confrontati con il percorso.

Riproduzione proposta: creare record sintetici di due configurazioni per lo stesso cutoff e stessa ancora, scambiare JSON e NPY insieme, senza ricalcolare hash. Il riuso deve essere rifiutato. Provare anche cutoff diversi con ancora identica.

Correzione: verificare richiesta, cutoff, simbolo, lookback, orizzonte, seed, livelli, provider, revisione, input_mode, sample_count, digest atteso del contesto e configurazione contro i valori attesi prima del riuso e dello scoring. Legare record e selezione al run autorizzato. Verificare anche le failure record e le popolazioni congelate. Un self-hash serve a rilevare alterazioni accidentali, non prova da solo la provenienza.

### R60 — MEDIUM, BLOCCANTE per il protocollo completo — output secondari incompleti

`kronos_experiment.py:859–895, 897–983, 985–1048`; specifica `metrics`, `artifacts`. Il parquet è popolato soltanto da Kronos selezionato e Random Walk su BTC valutazione, con forecast_return/actual_return/tradable_return: non contiene quantili, hash dei record/campioni, né righe per gli altri provider o ETH. Le diagnostiche probabilistiche sono limitate all'orizzonte primario; non viene calcolato il confronto Brier con frequenza empirica del contesto e 0,5 né il CRPS della baseline empirica previsti dalla specifica. Mancano in report i conteggi/dettagli completi delle esclusioni primarie richiesti. I dati grezzi dei forecast sono in record separati, quindi sono recuperabili ma l'artefatto promesso non è ancora prodotto.

Riproduzione proposta: eseguire fixture end-to-end e verificare colonne e copertura di provider, asset e orizzonti contro la specifica, non solo l'esistenza dei file.

Correzione: completare gli output dichiarati o proporre una modifica esplicita della DRAFT prima del lock. Non modificare le metriche dopo l'esecuzione reale.

### R61 — MEDIUM, BLOCCANTE operativo — budget e preflight incompleti

`kronos_experiment.py:258–289, 400–442, 669–683, 743–789, 792–840`; specifica `compute_budget`. La frazione CUDA 0,75 è applicata, ma non si vede un controllo cumulativo del tetto di 72 ore o una sospensione al superamento di 1,5 volte la stima per fase; nemmeno la registrazione GPU prima/dopo prevista. La cache viene svuotata quando cambia modello, non a ogni configurazione. Timestral è caricato tardi, dopo le previsioni primarie di valutazione; il pacchetto mancante su Sirio è già dichiarato dall'autore. Il checkpoint di preflight CP-E06.5.0 richiede verifica dei pin prima di qualunque forecast, CP-E06.5.1 anticipa lo sviluppo.

Riproduzione proposta: usare clock e provider sintetici per superare i limiti e verificare pausa/ripresa con contatore persistente; testare dipendenza Timestral assente. Eseguire benchmark GPU sintetico a S=128 con cap 0,75 per tutte le configurazioni e registrare picchi. Il revisore non può confermare il comportamento CUDA.

Correzione: preflight di ambiente, pin e dipendenze; limite persistente o procedura operativa verificabile esplicitamente approvata; log GPU; non fermare il server LLM senza autorizzazione. La mancata disponibilità del pacchetto Timestral è un prerequisito operativo, non prova che Kronos non funzioni.

### R62 — MEDIUM, da risolvere prima del lock — replica ETH e campioni insufficienti

`kronos_experiment.py:883–895` applica l'etichetta REPLICATED in base a skill positiva e p-value di conferma, ma non richiede il minimo di 300 cutoff né verifica il tasso di fallimenti ETH. La prosa corrente della replica non esplicita questi due vincoli, mentre per BTC sono obbligatori. Un ETH con appena 10 osservazioni può in teoria ricevere REPLICATED. Non cambia l'esito BTC.

Correzione proposta: definire e testare esplicitamente i minimi e il budget di errori ETH, prevedere INCONCLUSIVE/INVALID_SECONDARY o equivalente in caso di insufficienza/violazione. Se si decide diversamente, motivarlo nel protocollo.

### R63 — MEDIUM, da risolvere prima del lock — Holm e test secondari mancanti

`kronos_experiment.py:902–909, 924–976`; `forecast_metrics.py:330–338`. Holm è applicato correttamente per finestra sui test effettivamente presenti. Tuttavia i test omessi per provider invalido non entrano nel numero di ipotesi della famiglia: il codice riduce la cardinalità rispetto alle famiglie preregistrate (15, 4, 2, 24). Se si vuole conservare la correzione sulle famiglie fissate, i confronti non eseguibili devono contare come non rifiutati (p=1 ai soli fini di Holm) oppure la regola alternativa va definita prima. Il problema non cambia H1.

Riproduzione proposta: famiglia S4 con un confronto indisponibile; confrontare p aggiustati con famiglia completa in cui i test mancanti valgono 1. Registrare esplicitamente NOT_RUN/INVALID_SECONDARY separatamente dal p-value usato per la correzione.

### R64 — LOW, non bloccante isolatamente — capacità multivariata

`forecast_provider.py:345–353` rifiuta multivariate se non dichiarato ma non rifiuta la capability MULTIVARIATE dichiarata senza risultato, diversamente da quantili e samples. Aggiungere test speculare e regola. Non influisce direttamente sulla MAE del close.

## Verifica statistica indipendente (limitata)

Lettura statica `forecast_metrics.py:226–349`: HAC Bartlett, HLN con h=1, stationary bootstrap a blocchi geometrici, Holm, CRPS fair e stima MDE appaiono coerenti con le formule dichiarate. Non è una verifica numerica dell'implementazione del repository. La guardia per varianza degenere è prudente. La selezione usa correttamente la distanza dal massimo; la MAE usa la mediana quando disponibile.

Ho svolto un calcolo Monte Carlo sintetico indipendente (non usa codice del repo, prezzi reali o modelli). 6.000 repliche per scenario, seed 20261127. Errori accoppiati `e_rw = sigma*(t5 + 0.15*z)`, `e_model = sigma*(t5 - 0.15*z)`, dove log-volatilità segue AR(1) 0.93 con innovazione normale 0.18, sigma=0.02*exp(v); z segue AR(1) con phi in {0, 0.3, 0.6} e innovazioni normali di varianza 1-phi²; inizializzazione a zero. Le loss assolute sono scambiabili sotto H0; sotto alternative la loss del modello è moltiplicata per 1-delta. Formula HAC/HLN della specifica, p-value mediante scipy.stats.t. Risultati (tasso di rifiuto al 5%):

| n | phi | H0 | delta 2% | delta 5% |
|---:|---:|---:|---:|---:|
|245|0.0|5.23%|26.23%|79.95%|
|245|0.3|5.43%|26.18%|78.10%|
|245|0.6|5.42%|26.52%|79.43%|
|356|0.0|4.55%|31.67%|90.45%|
|356|0.3|5.37%|32.48%|90.52%|
|356|0.6|5.08%|33.12%|90.10%|

La dimensione è vicina al 5% in questo disegno, ma la potenza a 2% è modesta. Questi sono scenari illustrativi, non stime di potenza di Kronos, non coprono tutte le dipendenze seriali e non validano la copertura bootstrap o l'implementazione originale. Non cambiare delta sulla base di questa simulazione. La MDE reale del protocollo resta quella calcolata sul solo sviluppo dopo selezione.

## Prove e limiti

| Prova | Atteso | Osservato | Esito |
|---|---|---|---|
| Lettura prompt e codice via GitHub a commit fissato | Fonti accessibili | Prompt, spec e moduli principali letti | PASS (accesso) |
| git ls-remote | Raggiungibilità clone | DNS non disponibile | BLOCKED |
| Suite core | 744 passed, 3 skipped (autore) | Non eseguita | NOT_RUN |
| Suite Kronos | 39 passed, 1 skipped (autore) | Non eseguita | NOT_RUN |
| Pretraining/checkout upstream | verifica indipendente equivalenza percorsi | Solo adapter E06 letto; upstream e runtime non verificati | NOT_RUN |
| ETH/BTC 70 file per snapshot | digest e anomalie verificati | Non letti file dati | NOT_RUN |
| Guardie e ripresa | test sintetici avversariali | Ispezione statica; riproduzioni proposte | PARTIAL/BLOCKED |
| Statistica | formule e simulazione sintetica | lettura statica e Monte Carlo indipendente | PARTIAL |
| Budget CUDA | prova a cap 0,75 su Sirio | Non eseguita | NOT_RUN |

## Verdetto per area

- Contratto: PARTIAL, R59/R64; equivalenza percorsi upstream e modello reale non verificate.
- Dati e CP08: NOT_VERIFIED indipendentemente; nessuna modifica richiesta sulla sola base del resoconto.
- Disegno e selezione: impostazione coerente nella spec; non rimettere in discussione D4–D8 senza evidenza. Confermare cutoff e snapshot indipendentemente.
- Statistica: PARTIAL, R62–R63 e simulazione indicativa; test indipendenti completi ancora necessari.
- Runner e integrità: BLOCKED R56–R59.
- Output: BLOCKED R60 per coerenza con la specifica.
- Budget: BLOCKED R61; preflight e prova GPU mancanti.

## Azioni richieste

Correggere R56–R61, risolvere R62–R63 prima del lock, aggiungere il test di R64. Produrre commit e handoff con nuove prove sintetiche, poi revisione indipendente delta con clone eseguibile; rieseguire le prove richieste dal prompt che qui sono rimaste NOT_RUN. Mantenere DRAFT. Nessuna autorizzazione a generare previsioni sperimentali, fare merge o modificare E05/P1.

## Riferimenti

- [Prompt di revisione](https://github.com/pietropassantini/crypto-decision-lab/blob/363227f/docs/REVIEWER-PROMPT-E06-PRE.md)
- [Specifica](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/config/experiments/E06-kronos-zero-shot-v1.json)
- [Runner](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/src/crypto_decision_lab/kronos_experiment.py)
- [Metriche](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/src/crypto_decision_lab/forecast_metrics.py)
- [Contratto](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/src/crypto_decision_lab/forecast_provider.py)
- [Runtime](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/src/crypto_decision_lab/kronos_runtime.py)
- [Provider Kronos](https://github.com/pietropassantini/crypto-decision-lab/blob/f6effaa/src/crypto_decision_lab/kronos_provider.py)
