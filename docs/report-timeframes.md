# Studio dei timeframe con i costi reali di Alpaca (crypto), 4 dicembre 2026

## La domanda

Le strategie della piattaforma reggono i costi reali di Alpaca sulle barre crypto a 15 minuti, a 1 ora o giornaliere?
Lo studio risponde con la validazione della piattaforma stessa.

## Come è stato fatto

Ogni combinazione (coppia × strategia × timeframe) passa per **la stessa validazione della piattaforma**: stesso
walk-forward su 4 periodi, stessa griglia di stop e take profit, stesso stress test e stessi criteri
(`opportunities.judge`). I trade out-of-sample di tutti i periodi sono poi sommati per timeframe.

- **Coppie:** BTC, ETH, SOL, LTC, LINK, AVAX, DOGE, UNI, AAVE, BCH (contro USD).
- **Strategie (8):** ema_crossover, macd, donchian_breakout, momentum_breakout, rsi_reversion,
  volatility_expansion, bollinger_reversion, zscore_reversion. Solo long, perché Alpaca non permette lo short sulle
  crypto.
- **Dati:** barre ufficiali Alpaca, senza chiave.
  - 15 minuti: 20.000 barre, circa 7 mesi.
  - 1 ora: 20.000 barre, circa 2,3 anni.
  - 1 giorno: tutte quelle disponibili, circa 6 anni.
- **Costi:**
  - commissione Alpaca crypto 0,25% taker e 0,15% maker per lato;
  - spread 5 bp e slittamento 5 bp per lato (i valori predefiniti delle impostazioni di rischio).
- **Rischio:** 0,5% per trade. Gli R non dipendono dal capitale.
- **Script:** `backend/app/scripts/timeframe_study.py`. Risultati per ogni setup:
  `docs/report-timeframes.results.json`.

## Risultati

| Timeframe | Trade OOS | R medio | R mediano | Vincenti | R prima dei costi | **Costi per trade** | Durata mediana di uno stop | Setup che passano |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| 15 minuti | 51.082 | **−1,19** | −1,22 | 22% | −0,15 | **1,04 R** | 3,5 ore | 0 su 80 |
| 1 ora | 79.164 | **−0,30** | −0,52 | 34% | +0,06 | **0,36 R** | 17 ore | 0 su 80 |
| 1 giorno | 4.825 | **+0,08** | −0,37 | 38% | +0,13 | **0,06 R** | 9 giorni | 13 candidate, 0 validati |

Setup con R medio positivo: 5 su 80 a 15 minuti, 18 su 80 a 1 ora, 32 su 80 a 1 giorno.

### Per strategia (R medio out-of-sample)

| Strategia | 15 minuti | 1 ora | 1 giorno |
|---|---:|---:|---:|
| macd | −1,14 | −0,16 | **+0,37** |
| momentum_breakout | −1,25 | −0,42 | +0,09 |
| ema_crossover | −1,44 | −0,33 | +0,05 |
| donchian_breakout | −1,15 | −0,27 | −0,02 |
| bollinger_reversion | −1,32 | −0,37 | −0,02 |
| zscore_reversion | −1,06 | −0,47 | −0,05 |
| volatility_expansion | −1,00 | −0,20 | −0,21 |
| rsi_reversion | −1,15 | −0,24 | **−0,59** |

## Cosa vuol dire

1. **A 15 minuti nessuna strategia può guadagnare con questi costi.** Ogni trade parte con più di 1R di costi, perché
   lo stop è vicino e lo 0,5% di commissioni pesa più del movimento atteso. Anche prima dei costi il risultato è
   negativo (−0,15R). È il timeframe delle tue impostazioni attuali, ed è quello che ho visto nei tuoi ordini DOGE:
   entrata e stop dopo pochi minuti.
2. **A 1 ora i costi (0,36R) si mangiano un vantaggio piccolo** (+0,06R prima dei costi). Nessun setup supera la
   validazione. È la stessa conclusione dello studio sulle uscite del 19 novembre.
3. **Sul giornaliero i costi pesano poco (0,06R)** e il risultato medio è leggermente positivo, +0,08R. È l'unico
   timeframe in cui qualche setup arriva al livello candidate (13 su 80). Nessuno arriva a validated.

## Cautele

- **Test multipli.** Su 80 setup, qualche candidate esce per caso. 13 su 80 (16%) è più di quanto mi aspetterei dal
  solo caso, ma **non è una prova**: per questo nessuno arriva a validated, che richiede significatività statistica.
- **macd giornaliero +0,37R** su 1.492 trade è il risultato migliore, ma i suoi trade si sovrappongono (10 coppie
  crypto molto correlate tra loro). Il campione efficace è più piccolo di quanto sembri.
- **Durata dei dati.**
  - Le barre a 15 minuti coprono solo 7 mesi: un solo regime di mercato.
  - Le barre giornaliere coprono 6 anni, che includono il ciclo 2021–2022.
- **Le azioni non sono incluse.** Le barre azionarie di Alpaca richiedono la tua chiave, che da qui non uso. Per le
  azioni Alpaca non applica commissioni, quindi il quadro può essere diverso: con commissioni a zero i costi sono
  solo spread e slittamento.
- **Bug trovato durante lo studio.** Con quantità grandi (DOGE) l'arrotondamento al lotto perdeva un lotto nel 4% dei
  casi e dichiarava "non multiplo del lotto" il 10% delle quantità corrette. L'ho corretto (BUG-2026-12-04a); lo studio
  è stato rifatto con la correzione.

## Raccomandazioni (le impostazioni le cambi tu)

1. **Togli 15m e 1h dai timeframe per le crypto.** Con le commissioni di Alpaca non c'è margine.
2. **Usa il giornaliero (1d)**, dove i costi sono trascurabili rispetto al movimento.
3. **Spegni l'exploration** (−0,57R sui tuoi 57 trade reali).
4. Per le azioni, dove Alpaca non ha commissioni, lo stesso studio va rifatto con la tua chiave, sul tuo sistema.

## Confronto con i trade reali (trade_study sul sistema dell'utente, 4 dicembre)

Sono 346 trade chiusi dalla regola della strategia (stop, take profit o segnale). Le chiusure manuali, gli incroci,
la polvere e le correzioni degli split sono esclusi.

| Gruppo | Trade | R medio | Stop | Stop entro 1 h | Distanza stop | Costi in R |
|---|---:|---:|---:|---:|---:|---:|
| 1h azioni | 185 | −0,25 | 60% | 7% | 5,1% | 0,04 |
| 15m azioni | 48 | −0,30 | 65% | 52% | 2,9% | 0,08 |
| 15m crypto | 40 | −0,34 | 68% | 56% | 0,8% | 0,55 |
| **5m crypto** | 21 | **−2,34** | 86% | 89% | 0,36% | **1,13** |
| 1h crypto | 18 | −0,50 | 44% | 25% | 2,0% | 0,21 |
| 1d azioni | 15 | −0,31 | 67% | 20% | 8,9% | 0,02 |

- **Crypto intraday:** costi e stop stretti confermano lo studio. A 5 minuti ogni trade parte con più di 1R di costi e
  gli stop scattano quasi tutti entro l'ora.
- **Azioni:** i costi sono trascurabili (0,02–0,08R), eppure il risultato è negativo anche prima dei costi (circa
  −0,2R a 1 ora). Lì il problema non sono i costi ma l'assenza di vantaggio delle strategie. Lo studio dei timeframe
  sulle azioni non è stato fatto: servono i dati azionari salvati sul sistema dell'utente.
- **Strategie e strumenti positivi** (zscore_reversion +0,52R su 16 trade, LITE +1,02R su 13): campioni troppo piccoli
  per distinguerli dal caso.
