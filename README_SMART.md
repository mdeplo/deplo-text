# Smart squash (fork di vhs-teletext)

Fork di [ali1234/vhs-teletext](https://github.com/ali1234/vhs-teletext) che aggiunge una
correzione "contestuale" dei caratteri teletext, pensata per catture da VHS in italiano.
I file originali di upstream restano intatti (cambiano solo `setup.py` e `__main__.py`),
così il fork si riallinea facilmente con ali1234.

## Cosa aggiunge

| Comando | Cosa fa |
|---|---|
| `teletext squash --smart` | squash che conserva tutti i voti e sceglie ogni carattere in base al contesto, ricostruisce le intestazioni e trova i tagli della registrazione |
| `teletext fix` | stessa correzione su un `.t42` già squashato (una copia per pagina) |
| `teletext html --localcodepage ita` | set nazionale italiano (à è é ì ò ù ° £ ç) nelle pagine HTML |

### Come decide `--smart`

1. **Voto per posizione con modello imparato dalle copie**: dove le copie concordano a
   maggioranza (≥60%) il programma impara quali caratteri il nastro scambia e con che frequenza
   (es. spazio→`@`, `e`→`j`, `r`→`t`). Le posizioni incerte (pareggi, 1-1-1) si decidono con
   questo modello più la frequenza dei caratteri, anche per spazi, colori e mosaici.
   Le copie con errore di parità contano un decimo (con vhs-decode di solito non ce ne sono:
   il deconvolutore produce sempre caratteri con parità valida).
2. **Voto tra pagine** (grafica e colori): le righe che si ripetono su molte pagine dello
   stesso magazine (loghi, bande, cornici, footer) vengono votate su tutte. Corregge mosaici e
   codici di controllo, dove un dizionario non serve. Cifre escluse (contatori e date cambiano).
3. **Decodifica per parola**: per ogni parola genera le grafie possibili dalle letture delle
   copie e da un modello di confusione imparato dalla cattura stessa (es. `e→i`, `I→J`, `M→U`,
   `n→.`), e le valuta con P(letture | parola) × frequenza della parola (wordfreq + hunspell).
   Le copie non sono trattate come indipendenti: gli errori sistematici si ripetono uguali in
   tutte, quindi il dizionario può ribaltare anche un voto unanime se la parola è assurda.
4. **Parole spezzate a capo** (`Fos-` / `sanova`) valutate unite.
5. **Errori su parole vere** (`delli`→`delle`, `li`→`le`) se la cattura mostra la confusione
   `e→i` in modo sistematico.
6. **Punto al posto di `n`** (`a.che`→`anche`), senza toccare le abbreviazioni (`P.zza`, `C.so`, `V.le`).
7. **Raggruppamento per contenuto** (`--regroup`, attivo di default): lo squash originale
   raggruppa le copie per sottocodice, che sui nastri rovinati si legge male, e così mescola
   sottopagine diverse (pagine a rotazione 1/8…8/8) o spezza la stessa in più gruppi. Le copie
   di ogni pagina vengono invece raggruppate per somiglianza (solo sulle righe ricevute), con due
   passate di riassegnazione e fusione dei gruppi quasi identici; poi ogni sottopagina riceve un
   sottocodice unico (il più votato dalle sue copie, o il primo libero).
8. **Recupero delle sottopagine viste meno di `-d` volte** (`--rescue`, attivo di default con
   `--smart`): riattaccate alla loro pagina se il contenuto coincide (intestazione letta male),
   riunite tra loro se sono copie isolate della stessa pagina, scartate se fantasma (numero di
   pagina esadecimale, o contenuto uguale a un'altra pagina del magazine) o illeggibili,
   tenute se almeno il 40% delle parole è valido. Sulla registrazione di prova: da 484 a 634
   sottopagine, 16 numeri di pagina in più.
9. **Intestazioni** (`--headers`, attivo di default): il formato non è presunto, viene
   imparato dai dati perché ogni canale lo scrive a modo suo:
   - l'**orologio** si cerca in ogni posizione e forma (`HH:MM:SS`, `HH:MM`, `HHMMSS`, qualsiasi
     separatore) e si tiene quella coerente con lo scorrere del flusso (pacchetti al secondo
     stimati dai dati: 800 con `deconvolve --keep-empty` su PAL);
   - la registrazione viene divisa in **segmenti continui**: un salto dell'orologio è una pausa
     o un taglio del nastro, o un cambio di canale. I gruppi di letture creati dagli errori
     sistematici sulle cifre (13 letto 23 = +10 h) si riconoscono perché si sovrappongono nel
     tempo a un segmento vero;
   - le colonne uguali su tutte le pagine di un segmento (nome del servizio, data) sono votate
     su tutte le intestazioni e corrette con il modello degli errori e il dizionario
     (TELJVIDEO → TELEVIDEO);
   - il numero di pagina, se il canale lo scrive (rilevato per segmento), viene dal codice
     Hamming; le altre colonne sono votate tra le copie della pagina;
   - l'ora di ogni pagina è quella dell'**ultima ricezione completa** (ultima copia con tutte
     le righe), calcolata dalla posizione nel flusso;
   - se le copie di una pagina non hanno il formato del segmento (altro canale), la sua
     intestazione resta solo votata.
   Con `--segments FILE` si ottiene il TSV dei segmenti (ora di inizio e fine, salto dal
   precedente).
10. **Correzioni manuali**: `teletext/smartdata/overrides_it.tsv` più un file tuo con `--overrides`.

Ogni modifica finisce nel report TSV (`--report`), con il motivo
(`template xN`, `dict`, `vote+dict`, `manual`, `e->i`, `dot=n`, `(hyphen)`).

## Installazione (Ubuntu / WSL)

```zsh
sudo apt install -y hunspell-it
git clone -b smart-squash https://github.com/mdeplo/vhs-teletext.git ~/vhs-teletext-smart
pip install --user -e "$HOME/vhs-teletext-smart[smart]"
```

## Uso con vhs-decode (.tbc)

```zsh
teletext deconvolve --keep-empty -c tbc INPUT.tbc > raw.t42
teletext squash --smart --lang it --report squash.report.tsv raw.t42 > squashed.t42
teletext html --localcodepage ita html/ squashed.t42
```

Per file già squashati con la versione standard:

```zsh
teletext fix --lang it --report fix.report.tsv vecchio.squashed.t42 > corretto.t42
```

## Collaudo

`misc/smart_simulate.py` genera N copie rumorose di ogni sottopagina partendo da un `.t42`
pulito (errori casuali per copia, anche con parità rotta, più errori sistematici uguali in
tutte le copie) e confronta squash standard e `--smart`.

Risultato su una cattura reale di 514 sottopagine, 5 copie, 94.475 posizioni con rumore:

| | errori iniettati rimasti | modifiche fuori dal rumore |
|---|---|---|
| squash standard | 839 | 0 |
| squash --smart | 451 (−46%) | 467, in gran parte correzioni di errori già presenti nel file di partenza |

### Su una registrazione reale (leave-copies-out)

Registrazione VHS del 09/12/2026, 977 gruppi di sottopagine. Riferimento: consenso dello
squash di tutte le copie, sulle 215 sottopagine con almeno 8 copie (174.771 posizioni).
Poi squash con solo 3 o 5 copie per pagina:

| copie | | errori totali | sulle lettere |
|---|---|---|---|
| 3 | standard | 7,05% | 12,03% |
| 3 | `--smart` | **4,46%** (−37%) | **7,06%** (−41%) |
| 5 | standard | 3,19% | 5,37% |
| 5 | `--smart` | **1,97%** (−38%) | **2,55%** (−53%) |

## Limiti noti / da affinare con catture grezze vere

- Nomi propri in maiuscolo possono essere "corretti" verso una parola comune (FASTLINE→FASTLANE).
- Ambiguità morfologiche senza contesto di frase (`tutti`/`tutte`, `che`/`chi`) restano.
- Numeri, orari e orologio dell'header non sono ancora toccati.
- Le pagine recuperate con `--rescue` hanno spesso una sola copia: sono incomplete e con
  più errori (resta solo la correzione a dizionario). Per escluderle: `--no-rescue`.
