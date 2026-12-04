# Gap analysis: "Quant AI Trader – Analisi e Piano di Integrazione" contro il codice attuale (4 dicembre 2026)

Il documento chiede di partire da un audit, per distinguere ciò che esiste, ciò che va migliorato e ciò che manca,
prima di toccare il codice. Questa è quella verifica, fatta sul codice e non sulla descrizione del progetto.

**Legenda:**
- **Esiste**: funziona ed è coperto da test.
- **Parziale**: c'è una base da estendere.
- **Manca**: va costruito.

## 0. Punto di partenza (sezione 2 del documento): conferme e correzioni

| Voce del documento | Verifica |
|---|---|
| Python, FastAPI, PostgreSQL, Redis, Celery, SQLAlchemy, Alembic | **Confermato.** |
| Next.js, React, Tailwind | **Confermato.** |
| Alpaca come provider principale; Tiingo, Alpha Vantage, EODHD, Finnhub, OpenFIGI | **Confermato.** Gli altri connettori sono spenti di default. |
| 17 strategie | **Confermato:** `strategies/library.py`. |
| Regime, feature engineering, triple barrier, purged validation, drift | **Confermato:** `quant_ai/regime.py`, `machine_learning/`, `datahub/features.py`. |
| Backtest event-driven, next-bar, costi, walk-forward | **Confermato.** I costi della validazione sono quelli del conto che opera (dal 2/12), con stress test a costi doppi. |
| Alpaca paper e live emulato | **Confermato.** Il live richiede un'autorizzazione di deployment e un'approvazione per ogni ordine. |

## 1. AI Research Engine (sezione 3.1, priorità molto alta)

| Fase | Stato | Cosa c'è / cosa manca |
|---|---|---|
| Acquisizione di paper e documenti | **Manca** | Nessun archivio di fonti. |
| Analisi AI (estrazione di ipotesi, variabili, assunzioni) | **Manca** | `quant_ai/analyst.py` è un analista **deterministico** (statistiche e Optuna sui parametri), senza modello linguistico. |
| Generazione di ipotesi | **Manca** | |
| Specifica quantitativa (variabili, regole, dati richiesti) | **Parziale** | Le strategie sono plug-in con parametri validati (`StrategyParams`), ma non esiste un formato di "ipotesi" dichiarativa. |
| Test automatico senza accesso al live | **Esiste** | Walk-forward e `judge`: il backtest non tocca broker reali. |
| Valutazione e promozione | **Esiste** | Livelli validated / candidate / rejected, criteri versionati (`CRITERIA`), Benjamini-Hochberg, rivalidazione periodica. |

**Da decidere prima di costruire:** quale modello linguistico usare, con quale chiave e con quale budget. Il
documento vuole che l'AI generi ipotesi e codice sperimentale **senza** certificare profittabilità né promuovere nulla:
questo vincolo è già garantito dalla pipeline di validazione, che resta l'unico canale di promozione.

## 2. Feature engineering e analisi dei volumi (sezione 3.2, priorità molto alta)

| Feature | Stato | Dove |
|---|---|---|
| Relative Volume (RVOL) per fascia oraria | **Esiste nel data hub** | `datahub/features.py` `rvol_tod` (stessa ora delle sessioni precedenti) e `rvol_roll`. |
| Distanza dal VWAP | **Esiste nel data hub** | `vwap_session`, `vwap_dist`. |
| Volume delta / CVD | **Parziale** | `trade_flow` calcola buy/sell volume e `volume_imbalance` **solo da dati tick con il lato dell'aggressore** (crypto da exchange). Dalle candele Alpaca non è ricavabile: come chiede il documento, nessun proxy sarà presentato come order flow reale. |
| Volume imbalance da order book | **Parziale** | `orderbook()` calcola `imbalance_1/5/all` da snapshot del book. Il piano Alpaca attuale non fornisce book profondo per le azioni. |
| Ampiezza dell'opening range | **Manca** | |
| Breakout strength | **Manca** | |
| ATR / regime di volatilità | **Esiste** | `indicators.atr`, `quant_ai/regime.py`, sizing con `target_volatility`. |

**Il gap principale:** queste feature esistono nel data hub di ricerca, ma **nessuna strategia le usa**. Le
strategie leggono solo OHLCV e indicatori classici (`strategies/indicators.py`). Serve un ponte: feature calcolate in
modo causale, identico in backtest e live, e disponibili alle strategie come colonne.

## 3. Opening Range Breakout (sezione 3.3, priorità alta)

**Manca del tutto.** Cosa c'è già per costruirla:

- barre intraday ufficiali Alpaca a 1 minuto per le azioni USA (`market_data/intraday.py`), con calendario di sessione;
- filtro di sessione e "regime fit";
- tutta la pipeline di validazione, rischio ed esecuzione.

**Vincolo da tenere presente** (anche nel documento): con il piano Alpaca Basic il tempo reale è **solo IEX**, una
borsa tra tante. Lo storico consolidato è disponibile con 15 minuti di ritardo. La piattaforma già etichetta il feed
di ogni dato, e la validazione usa lo stesso feed del live.

## 4. Data & Execution Infrastructure (sezione 3.4, priorità media)

| Requisito | Stato |
|---|---|
| Separazione dati / esecuzione | **Esiste.** Provider dati e adapter broker sono interfacce distinte; le strategie non conoscono né il provider né il broker. |
| Prezzo teorico, richiesto, effettivo, slippage | **Parziale.** Dal 30/11 ogni uscita stop/target registra livello pianificato e slittamento (R e bp). **Mancano** lo slittamento d'**entrata** (prezzo del segnale contro esecuzione) e il prezzo richiesto. |
| Latenza | **Manca.** Gli orari di ordine e fill ci sono, ma la latenza non è calcolata né riportata. |
| Coerenza backtest / live | **Parziale.** Stessa pipeline, stesso feed, filtri e profili, costi del conto; il monitor di deriva live/validazione è attivo dal 2/12. |
| Provider alternativi (dxFeed) | Non serve ora. Il documento stesso dice di valutarli solo dopo aver dimostrato un collo di bottiglia, e oggi il collo di bottiglia sono le strategie, non i dati. |

## 5. Portfolio & Risk Management (sezione 3.5, priorità alta)

| Requisito | Stato |
|---|---|
| Rischio per singola operazione | **Esiste:** sizing sul rischio, costi inclusi. |
| Esposizione per strumento, strategia, conto; leva; margine | **Esiste:** `risk/engine.py`. |
| Esposizione correlata tra posizioni aperte | **Esiste:** soglia di correlazione e limite di esposizione correlata. |
| Daily loss e max drawdown | **Esiste**, con circuit breaker. |
| Riduzione delle size con volatilità alta | **Esiste** (`target_volatility`), spenta di default. |
| Kill switch e politiche d'emergenza | **Esiste.** |
| Concentrazione per settore | **Manca.** Il catalogo ha un campo `sector`, popolato solo da alcuni provider. |
| Beta verso SPY e QQQ | **Manca.** |
| Risk budget per strategia (in rischio, non in esposizione) | **Parziale.** C'è il limite di esposizione per strategia, non un budget di rischio agli stop. Per le crypto c'è il cap aggregato (`crypto_factor_cap`). |

## 6. Ciclo di vita delle strategie (sezione 4)

| Stato del documento | Oggi |
|---|---|
| Research | **Manca.** Nessuna ipotesi registrata prima del codice. |
| Experimental | **Parziale:** è l'"exploration" (setup bocciati e tradati su paper). |
| Validated | **Esiste** (`validated`, più il livello intermedio `candidate`). |
| Paper | **Parziale.** Candidate ed exploration vanno solo su paper, ma non c'è uno stato esplicito "in osservazione su paper" con criteri d'uscita. |
| Approved | **Manca** come stato. Oggi il "live" è un'autorizzazione di deployment, non per strategia. |
| Rejected / Retired | **Parziale.** `rejected` esiste; `retired` (ritirata dopo il live) no. |

**Scheda strategia:**
- **Esiste in pezzi:** validazione con risultati OOS, analytics per strategia ed evidenza, deriva live contro
  validazione.
- **Manca:** l'ipotesi e la fonte, la data di revisione e un registro unico. Le validazioni di ogni test, anche
  fallito, sono già salvate (`research_items`), ma senza legame con un'ipotesi.

## 7. Ordine di lavoro proposto

Rispetta l'ordine del documento e le regole del progetto: ogni novità dietro configurazione spenta di default, test
solo in backtest e paper, niente live.

| Fase | Contenuto | Dipende da una tua decisione? |
|---|---|---|
| **1a** | **Ciclo di vita e registro degli esperimenti**: stati research → experimental → validated → paper → approved → retired/rejected; scheda strategia; ogni ipotesi e ogni test (anche fallito) registrati. Fondamento per tutto il resto. | No |
| **1b** | **AI Research Engine**: archivio delle fonti (paper caricati da te o link), estrazione di ipotesi con un modello linguistico, conversione in specifica quantitativa e in un esperimento in stato research. Promozione solo via validazione. | **Sì:** modello, chiave e budget |
| **2a** | **Feature di volume per le strategie**: RVOL per fascia oraria, distanza dal VWAP, ampiezza del range e forza del breakout, calcolate in modo causale e uguale in backtest e live. | No |
| **2b** | **Famiglia ORB** (azioni USA, finestre 5/15/30 min, long e short, conferme VWAP/RVOL/EMA singole e combinate, stop range o ATR, chiusura a fine sessione), testata su più titoli e regimi con la validazione completa. | No (usa i dati che la piattaforma già scarica) |
| **3a** | **Rischio di portafoglio**: concentrazione settoriale, beta verso SPY e QQQ, risk budget per strategia agli stop. | **Sì:** fonte dei settori (per esempio SEC SIC code, gratis, già nel sistema) |
| **3b** | **Esecuzione**: slittamento d'entrata, prezzo richiesto e latenza registrati per ogni ordine; report di qualità d'esecuzione. | No |

Da evitare, come dice il documento: decine di indicatori senza ipotesi, strategie generate dall'AI senza registro,
cambio di provider senza prova, promozione dal solo backtest.

## Stato dei lavori

- **1a, ciclo di vita e registro degli esperimenti: fatto (4 dicembre).**
  - Tabella `experiments` (migrazione 0009), API `/api/lifecycle`, pagina Research.
  - Le 17 strategie registrate come experimental; promozione automatica a validated solo con un setup validato.
  - Paper per decisione di una persona; approved solo da un amministratore, con almeno 30 trade su paper (configurabile),
    R medio positivo e nessun setup sotto la validazione.
  - Rejected e retired con motivo obbligatorio; ogni passaggio nella storia e nel registro di audit.
  - Opzione `lifecycle.enforce_for_live` (spenta): live solo per strategie approved.
  - Test: `tests/integration/test_lifecycle.py`.
- **1b, AI Research Engine: fatto (4 dicembre), spento di default.**
  - Archivio delle fonti (tabella `research_sources`, migrazione 0010): PDF caricati, testi incollati, link tenuti solo
    come riferimento con le tue note (mai scaricati: niente scraping).
  - Lettura con Claude (modello configurabile, predefinito Claude Opus 5.5, ragionamento adattivo, effort "high") in
    output strutturato: sintesi, affermazioni con pagina e forza dell'evidenza, ipotesi con meccanismo, variabili, regole
    d'entrata e uscita, dati richiesti e mancanti, bias, strategia registrata più vicina con parametri.
  - Niente viene creduto sulla parola: la strategia deve esistere, i parametri passano la validazione della strategia
    (altrimenti valgono i predefiniti), i timeframe devono essere supportati. Il testo della fonte è trattato come dato,
    non come istruzioni.
  - Un'ipotesi diventa un esperimento **research** (su richiesta, o subito con `auto_register`); la validazione parte
    sui dati salvati per gli strumenti che scegli. Nessuna promozione automatica, nessun codice generato ed eseguito.
  - Budget mensile in USD (predefinito 20): oltre, nessuna nuova lettura. La chiave sta solo nel `.env`
    (`QAT_ANTHROPIC_API_KEY`), mai nel database né nei report.
- **2a, feature di volume per le strategie: fatto (4 dicembre).**
  - Un'unica implementazione in `market_data/session_features.py`, usata sia dalle strategie (`strategies/indicators.py`)
    sia dal data hub: VWAP di sessione, RVOL per fascia oraria, opening range (noto solo a finestra chiusa), ampiezza
    del range in ATR, forza del breakout.
  - Test di causalità: troncare o alterare le barre future non cambia nessun valore passato.
- **2b, famiglia ORB: fatta (4 dicembre), sperimentale.**
  - Strategia `opening_range_breakout`, solo azioni ed ETF USA, finestre 5/15/30 minuti, long e short, conferme VWAP,
    RVOL ed EMA, stop sul lato opposto del range o in ATR, take profit in R, flat prima della chiusura (mai overnight).
  - L'Autopilot non la propone su barre giornaliere né su asset class diverse.
  - Studio sui dati salvati sul tuo sistema: `docker compose exec api python -m app.scripts.orb_study`. Finché lo
    studio non mostra setup validati, resta sperimentale.
- **3a, rischio di portafoglio: fatto (4 dicembre), tutto spento di default.**
  - Settore dal codice SIC della SEC (gratis, letto con l'indice dei filing che la piattaforma già scarica); mappa SIC
    → settore in `risk/factors.py`, approssimata e documentata.
  - Beta verso SPY e QQQ dalle barre giornaliere salvate (250 giorni, minimo 60), solo se il limite è acceso.
  - Limiti nuovi in Impostazioni → Risk limits: esposizione massima per settore, esposizione netta pesata per beta,
    budget di rischio per strategia agli stop. Il sizing riduce le posizioni per starci; il risk engine rifiuta il
    resto.
- **3b, qualità d'esecuzione: fatto (4 dicembre).**
  - Ogni ordine registra il prezzo del segnale, il prezzo su cui è stato inviato (aggiornato all'approvazione), l'orario
    d'invio e quello del primo fill.
  - Report: `/api/analytics/execution-quality` e il report di salute (`diagnose`). Riporta slittamento in bp (mediana
    e p90) e latenza, per conto, asset class, entrata/uscita e tipo d'ordine. I fill simulati sono riportati a parte:
    sono il modello di costo, non una misura.
  - Gli ordini precedenti al 4 dicembre non hanno questi dati e sono contati come "senza misura".
