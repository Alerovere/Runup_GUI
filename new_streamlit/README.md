# App Streamlit nel nuovo percorso

Questa è l’applicazione originaria, spostata in `new_streamlit/` per continuarne lo sviluppo. Sono conservate la pagina iniziale, **Manual Calculator**, **Wave Explorer**, **Runup Forecast**, i modelli, le funzionalità e le citazioni originali.

## Avvio locale

```sh
cd /Users/alessiorovere/Documents/GitHub/Runup_GUI/new_streamlit
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Aprire l’indirizzo indicato da Streamlit, normalmente `http://localhost:8501`. Per fermare l’app premere `Ctrl+C` nel Terminale.

## Contenuto

- `app.py`: pagina iniziale originale.
- `pages/`: le tre pagine originali, disponibili nella navigazione laterale.
- `src/`: tutti i moduli dell’app, con una copia autonoma di `runup_models.py`.
- `requirements.txt`: dipendenze originali dell’app.
- `old_versions/`: versioni storiche e dati di esempio già presenti.
- `.devcontainer/`: configurazione storica conservata per riferimento; assume che la cartella dell’app sia la radice del workspace.
- `ISOLAMENTO.json`: percorsi originari e hash dei file trasferiti.

Avviare l’app da questa cartella affinché gli import `src.*` usino i suoi moduli. L’ambiente `.venv/`, le cache e l’eventuale `.streamlit/secrets.toml` sono esclusi da Git. Nessun secret viene copiato o richiesto per aprire la home e il calcolatore manuale. Le funzioni Copernicus richiedono le credenziali configurate separatamente per Streamlit.

## Sito online indipendente

Il portale Pages continua a usare `forecast_site/`, `forecast_service/`, `config/`, gli script e le Actions esistenti. Il suo motore è **`../src/runup_models.py`**, che deve restare al suo posto. Il file `src/runup_models.py` in questa cartella è una copia indipendente destinata a Streamlit; i due file sono identici al momento del trasferimento e non vengono sincronizzati automaticamente.

Le dipendenze e il deployment del servizio di previsione restano separati. Questa cartella non viene pubblicata nel portale Pages.
