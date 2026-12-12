# Runup_GUI

La repository contiene il portale di ricerca **Onde a riva**, pubblicato su GitHub Pages, e l’app Streamlit originaria, spostata in **`new_streamlit/`** per continuarne lo sviluppo. `legacy_streamlit/` non è più presente.

## App Streamlit

`new_streamlit/` contiene la vecchia app completa: pagina iniziale, **Manual Calculator**, **Wave Explorer**, **Runup Forecast**, i relativi moduli e le dipendenze originali. Modelli scientifici, funzionalità e citazioni dell’app sono conservati. Non è una pagina vuota: è l’app precedente nel nuovo percorso.

Per avviarla dalla radice della repository:

```sh
cd new_streamlit
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Le istruzioni complete sono in [new_streamlit/README.md](new_streamlit/README.md).

## File necessari al portale online

| Percorso | Funzione |
| --- | --- |
| `forecast_site/` | Pagine pubbliche, grafici, loghi e risorse del sito. |
| `forecast_service/` | Acquisizione dei dati, calcoli, mappe, infografiche e Telegram. Dipendenze in `forecast_service/requirements.txt`. |
| `config/` | Località, settori, pendenze, soglie, climatologia, quote e cartografia elaborata. |
| `src/runup_models.py` | Motore scientifico ancora usato dal portale: conservarlo. |
| `scripts/` | Aggiornamento, invio Telegram e setup. |
| `.github/workflows/` | Verifiche, aggiornamento giornaliero e pubblicazione. |
| `tests/forecast/` | Verifiche di regressione del servizio. |
| `notebooks/` | Notebook di setup delle località e originali locali esclusi da Git. |
| `areas/` | Pacchetti delle località conservati nel progetto. |

Il file originale **`src/runup_models.py` deve restare nella posizione attuale** per il sito online. L’app Streamlit usa una propria copia dei moduli in `new_streamlit/src/`. I due motori sono indipendenti: modificare la copia Streamlit non modifica il file usato dal portale.

Le Actions del portale installano `forecast_service/requirements.txt` e pubblicano soltanto il sito preparato dal relativo workflow. Istruzioni in [forecast_site/README.md](forecast_site/README.md).
