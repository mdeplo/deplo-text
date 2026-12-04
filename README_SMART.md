# Smart squash (fork di vhs-teletext)

Fork di [ali1234/vhs-teletext](https://github.com/ali1234/vhs-teletext) che aggiunge una
correzione "contestuale" dei caratteri teletext, pensata per catture da VHS in italiano.
I file originali di upstream restano intatti (cambiano solo `setup.py` e `__main__.py`),
così il fork si riallinea facilmente con ali1234.

## Cosa aggiunge

| Comando | Cosa fa |
|---|---|
| `teletext squash --smart` | squash che conserva tutti i voti e sceglie ogni carattere in base al contesto |
| `teletext fix` | stessa correzione su un `.t42` già squashato (una copia per pagina) |
| `teletext html --localcodepage ita` | set nazionale italiano (à è é ì ò ù ° £ ç) nelle pagine HTML |

### Come decide `--smart`

1. **Voto pesato per posizione**: le copie con errore di parità contano un decimo.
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
7. **Correzioni manuali**: `teletext/smartdata/overrides_it.tsv` più un file tuo con `--overrides`.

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

## Limiti noti / da affinare con catture grezze vere

- Nomi propri in maiuscolo possono essere "corretti" verso una parola comune (FASTLINE→FASTLANE).
- Ambiguità morfologiche senza contesto di frase (`tutti`/`tutte`, `che`/`chi`) restano.
- Numeri, orari e orologio dell'header non sono ancora toccati.
- I parametri (soglie, pesi) sono tarati su dati simulati: vanno rivisti sulle catture grezze.
