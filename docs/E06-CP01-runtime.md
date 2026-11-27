# E06-KRONOS-ZS — CP-E06.1 Runtime Kronos e benchmark tecnico

**Data:** 2026-11-27 · **Autore:** Claude Opus 5.5 · **Branch:** `feat/e06-kronos-zero-shot`
**Decisioni applicate:** D1 (clone bloccato, verifica hash), D3 (benchmark GPU eseguito dall'operatore su Sirio),
approvate dal coordinatore il 2026-11-27. D2 (ETHUSDT) non serve in questo checkpoint.

Nessun dato di mercato è stato letto: il benchmark usa una passeggiata aleatoria sintetica con seed fisso e
calendario sintetico dal 2000-01-03.

## 1. Versioni bloccate

| Componente | Revisione | Verifica |
|---|---|---|
| Codice Kronos | `shiyu-coder/Kronos` commit `67b630e67f6a18c9e9be918d9b4337c960db1e9a`, tree `2a7aada0cadce7cab6071b9bf4fdd55216dcb16e`; coincide con `origin/master` il 2026-11-27 | `kronos_runtime.verify_checkout`: commit, tree e working tree pulito |
| Kronos-mini | HF `f4e68697d9d5aed55cef5c96aabc3376bcad9f81`, safetensors `a7d5f37e…197c` | `verify_weight_dir`: sha256 di `config.json` e `model.safetensors` |
| Kronos-small | `901c26c1332695a2a8f243eb2f37243a37bea320`, `b082dfcb…e020` | idem |
| Kronos-base | `2b554741eca47781b64468546e77fef3e85130e6`, `abff193a…4b83` | idem |
| Tokenizer-base | `0e0117387f39004a9016484a186a908917e22426`, `59d85f6a…6bee` | idem |
| Tokenizer-2k | `26966d0035065a0cae0ebad7af8ece35bc1fb51c`, `b97ec46b…8717` | idem |
| Campionamento (benchmark) | `T=1.0, top_k=0, top_p=0.9` (default di `predict`) | registrato nel JSON; valori per E06 da fissare in CP-E06.3 |

Le impronte complete sono in `src/crypto_decision_lab/kronos_runtime.py` (`WEIGHTS`). Qualunque differenza
blocca il caricamento (`KronosRuntimeError`).

### Ambiente isolato

- Extra opzionale `kronos` in `pyproject.toml` (torch, einops 0.8.1, huggingface_hub 0.33.1, safetensors 0.6.2,
  tqdm, psutil). Il core resta senza torch: `kronos_runtime` importa solo la libreria standard (test dedicato).
- Kronos non è un pacchetto installabile: clone in `var/vendor/kronos` (ignorato da Git), importato dal percorso
  verificato.
- Pesi in `var/hf-home` (ignorato da Git), caricati in modalità offline dopo il primo download.
- Deviazione dai pin upstream: upstream fissa `pandas==2.2.2`, che non ha wheel per Python 3.14; si usa la versione
  del progetto (`pandas>=2.1,<3`, qui 2.3.3). Il test di regressione upstream passa comunque (§3).

Installazione (Linux/Sirio, nessun componente di sistema):

```bash
python3 -m venv var/venv-e06
var/venv-e06/bin/pip install torch            # wheel CUDA adatta al driver di Sirio
var/venv-e06/bin/pip install -e ".[kronos,dev]"
git clone https://github.com/shiyu-coder/Kronos.git var/vendor/kronos
git -C var/vendor/kronos checkout 67b630e67f6a18c9e9be918d9b4337c960db1e9a
HF_HOME=var/hf-home var/venv-e06/bin/python -c "from crypto_decision_lab import kronos_runtime as k; \
  [k._resolve_weights(r, offline=False) for r in k.WEIGHTS]"
```

## 2. Pretraining: verifica testuale (chiude l'anomalia di CP-E06.0)

Da arXiv 2508.02739v1, appendice *Task Implementation Details → Forecasting Task Setup* (testo HTML scaricato e
cercato il 2026-11-27):

> "The pre-training data for Kronos extends up to June 2024. Consequently, our test period for all tasks begins in
> July 2024 to ensure a strict temporal separation between training and evaluation."

Tabella 13 (statistiche del corpus): riga *Binance — Crypto, Perpetual Swap — T, 5T, 15T, 30T, H, D, W — 997 asset —
1.237.002.843 osservazioni — inizio 2021/1/31*. Nella valutazione del paper, per crypto e forex *"we intentionally
exclude volume and amount fields, providing only the OHLC price"*.

Conseguenze per E06 (da riportare nella specifica CP-E06.3):

- Il BTCUSDT orario dal 2021-01-31 al 2024-06 è quasi certamente nel corpus (perpetual, prezzi praticamente uguali
  allo spot): finestre in quel periodo = **retrospettive e contaminate**, solo esplorative.
- Da luglio 2024 la separazione è dichiarata dagli autori, ma non verificabile da noi: evidenza storica "post-cutoff
  dichiarato", non indipendente. Lo resta solo la raccolta prospettica E06-P1.
- Gli autori hanno già pubblicato una valutazione su coppie spot Binance da luglio 2024: periodo e asset sono in
  parte gli stessi di E06.

## 3. Correttezza del runtime

| Prova | Esito |
|---|---|
| Test di regressione upstream `tests/test_kronos_regression.py` (small + Tokenizer-base alle revisioni bloccate, CPU, decodifica greedy, tolleranza relativa 1e-5 e MSE) | **4 passed** (77,5 s), offline |
| `tests/test_kronos_runtime.py` nel core (senza torch/Kronos) | 6 passed, 1 skipped |
| `tests/test_kronos_runtime.py` nel venv `kronos` (incluso il test di integrazione su mini) | 7 passed |
| Test di regressione upstream su Sirio (CPU del server, stesse revisioni) | 4 passed (16,7 s) |

## 4. Benchmark CPU (questa macchina)

`reports/e06/runtime_benchmark-cpu-smoke.json` (sha256 LF `00e081f7…dc2f`). Windows 11, 8 CPU logiche, 4 thread
torch, Python 3.14.0, torch 2.15.0+cpu. Profilo `cpu-smoke`, orizzonte 24, 2 ripetizioni, mediana in secondi per
previsione:

| Modello | L=128 S=1 | L=128 S=8 | L=512 S=1 | L=512 S=8 | RSS dopo il caricamento |
|---|---|---|---|---|---|
| mini | 0,61 | 3,61 | 1,77 | 23,1 | 304 MB |
| small | 4,57 | 18,6 | 8,65 | 62,9 | 437 MB |
| base | 8,22 | 62,6 | 36,4 | 324,5 | 706 MB |

La CPU basta per smoke test e verifiche puntuali del revisore, non per l'esperimento.

## 5. Benchmark GPU (Sirio)

Eseguito il 2026-11-27 dall'agente su richiesta del coordinatore, via SSH, in una directory isolata
`/home/sirio/e06-bench` (venv proprio, clone Kronos proprio, pesi in `var/hf-home`). Il checkout di produzione
`/home/sirio/projects/crypto-decision-lab`, il timer `crypto-decision-forward-backup` e le sessioni non sono stati
toccati. Nessun pacchetto di sistema installato. File copiati e verificati per sha256: lo script, `kronos_runtime.py`
e `__init__.py` di questo branch.

Ambiente: Ubuntu 26.04.1, kernel 7.0.0-44, 28 CPU logiche, 30 GB RAM, RTX 3060 12 GB, driver 595.99.02, Python
3.14.4, torch 2.15.0+cu132 (CUDA 13.2), cuDNN 9.26. Elenco pacchetti: `reports/e06/sirio-venv-freeze.txt`. Prima del
run: 4 MiB di VRAM occupati, nessun processo di calcolo (server LLM non attivo).

```bash
cd ~/e06-bench && HF_HOME=$PWD/var/hf-home HF_HUB_OFFLINE=1 venv/bin/python scripts/e06_kronos_benchmark.py \
    --device cuda --profile full --cpu-gpu-check --output reports/runtime_benchmark-sirio-cuda.json
```

Risultato: `reports/e06/runtime_benchmark-sirio-cuda.json` (sha256 LF `8828dfb9…4797`). Tutte le 36 celle `OK`,
nessun OOM, tutti i valori finiti, nessun prezzo non positivo.

Secondi per previsione (orizzonte 24, mediana di 3 ripetizioni dopo un warm-up):

| Modello | L | S=1 | S=8 | S=32 | S=64 | VRAM riservata di picco (S=64) |
|---|---|---|---|---|---|---|
| mini | 128 | 0,20 | 0,21 | 0,26 | 0,48 | 572 MB |
| mini | 256 | 0,20 | 0,21 | 0,48 | 0,90 | 1,3 GB |
| mini | 512 | 0,20 | 0,27 | 0,94 | 1,84 | 2,8 GB |
| small | 128 | 0,33 | 0,34 | 1,12 | 2,18 | 972 MB |
| small | 256 | 0,33 | 0,59 | 2,16 | 4,25 | 2,2 GB |
| small | 512 | 0,29 | 1,12 | 4,23 | 8,43 | 2,8 GB |
| base | 128 | 0,45 | 1,10 | 4,10 | 8,09 | 2,5 GB |
| base | 256 | 0,46 | 2,08 | 7,97 | 15,86 | 5,5 GB |
| base | 512 | 0,58 | 3,97 | 15,60 | 31,15 | 6,4 GB |

- Tempo di caricamento: mini 0,48 s, small 0,68 s, base 2,46 s (pesi locali). VRAM allocata dopo il caricamento: 31,
  109 e 410 MB. RSS del processo circa 1,8 GB (contesto CUDA).
- Oltre circa 8-32 campioni il tempo cresce linearmente con S: la GPU è satura e il throughput si stabilizza
  (mini L=512 circa 35 percorsi/s, small circa 7,6, base circa 2,0).
- Convivenza con un server LLM: la configurazione più pesante riserva 6,4 GB su 12. Un modello LLM fino a circa
  5 GB di VRAM può restare caricato. Con più memoria occupata la cella va in `OOM` e lo script prosegue.

Stima di costo per CP-E06.3: una previsione a 24 passi copre tutti gli orizzonti 1, 4, 8 e 24. A S=32, mini + small
+ base su L ∈ {128, 256, 512} costano circa 37 s per cutoff. Con circa 300 cutoff di sviluppo fanno circa 3 h di GPU;
la configurazione selezionata su circa 550 cutoff di validazione e conferma resta sotto le 3 h anche con base L=512.

## 6. Riproducibilità e tolleranze

- **Stesso seed, stesso device:** `seed_everything(seed)` prima di ogni previsione. Output identico al bit tra
  ripetizioni in tutte le 12 celle CPU e in tutte le 36 celle GPU (differenza massima 0). **Tolleranza dichiarata
  per E06: 0** (uguaglianza esatta) su stesso device, stessa versione di torch e stesso ordine delle chiamate. Un
  rerun che differisce è un'anomalia da indagare, non rumore.
- **CPU ↔ GPU (decodifica greedy, L=256, 24 passi):** mini identico al bit; small e base differiscono al massimo di
  7,6e-8 in relativo sul close (arrotondamento float32), senza divergenza di token. Con il campionamento i
  generatori CPU e CUDA sono diversi, quindi i percorsi differiscono per costruzione. **Le previsioni di E06 vanno
  prodotte tutte su `cuda` su Sirio**, con device registrato nella provenienza. La CPU serve solo per verifiche
  greedy, con tolleranza relativa 1e-6.
- **Sensibilità al seed** (differenza relativa massima sul close della media dei percorsi, seed s contro s+1, su
  dati sintetici):

  | S | mini | small | base |
  |---|---|---|---|
  | 1 | 2,0–5,4% | 2,7–3,6% | 2,5–4,8% |
  | 8 | 0,6–1,2% | 0,7–1,7% | 0,6–1,7% |
  | 32 | 0,35–0,65% | 0,3–0,7% | 0,5–0,65% |
  | 64 | 0,27–0,33% | 0,2–0,7% | 0,2–0,4% |

  Con S=1 il rumore di campionamento è dell'ordine della variazione tipica di BTC a 24 h: la previsione puntuale a
  un solo percorso non è utilizzabile. Per i quantili estremi (0,05 e 0,95) con S=32 si hanno solo 1-2 campioni
  nelle code: S va fissato in CP-E06.3 tenendo conto anche di questo (proposta: S=64 o superiore per la
  configurazione selezionata).
- **Geometria OHLC:** con S=1, small e base producono barre con high < max(open, close) o low > min(open, close)
  nel 4-12,5% dei passi. Con S ≥ 8 la media non ha violazioni. I percorsi singoli quindi non garantiscono barre
  valide: E06 valuta i target sul **close** e registra le violazioni come diagnostica, senza correggerle.
- **Media dei percorsi:** `predict()` media in spazio normalizzato e poi applica la trasformazione affine inversa.
  La media dei percorsi denormalizzati coincide quindi con l'output di `predict()`: è il test di equivalenza
  dell'estrazione dei percorsi in CP-E06.2.

## 7. Osservazioni sul codice upstream rilevanti per CP-E06.2

- `predict()` non controlla la lunghezza di `y_timestamp` né l'allineamento di `x_timestamp`: lo farà il provider.
- Il contesto normalizzato è tagliato a ±5 deviazioni standard prima della tokenizzazione: barre estreme sono
  troncate (comportamento del modello, da dichiarare).
- `top_k > 0` disattiva `top_p` (la funzione ritorna dopo il filtro top-k).
- Le feature di calendario non includono l'anno; minuto sempre 0 sull'orario.
- `amount` mancante viene approssimato upstream: il provider passa sempre `quote_volume` come `amount`.

## 8. Criteri di accettazione CP-E06.1

| Criterio | Esito |
|---|---|
| Almeno un modello esegue correttamente inferenza | PASS: mini, small e base su CPU e GPU; regressione upstream 4/4 su due macchine |
| Output OHLCV verificabile | PASS: 6 colonne × 24 righe per cella, controlli di geometria nel JSON (§6) |
| Nessun NaN/inf non gestito | PASS: 48/48 celle finite; il controllo è registrato per cella |
| Errori di memoria gestiti esplicitamente | PASS nel codice (`status: OOM` per cella, `empty_cache`, run che prosegue). Nessun OOM osservato: picco 6,4 GB su 12 |
| Versioni e configurazioni registrate | PASS (§1, `provenance` ed `environment` nel JSON, freeze del venv di Sirio) |
| Riproducibilità misurata, tolleranze documentate | PASS (§6): 0 su stesso device, 1e-6 relativo CPU↔GPU in greedy |

## 9. Ambiente lasciato su Sirio

`/home/sirio/e06-bench` (venv, clone Kronos al commit bloccato, pesi verificati, log e JSON) resta disponibile per
CP-E06.5. Si cancella con `rm -rf ~/e06-bench` e non ha effetti su altro.
