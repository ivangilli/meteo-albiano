# Pubblicazione web gratuita

L'applicazione è configurata per Render tramite `render.yaml`.

1. Carica su GitHub `MeteoAlbiano.py`, `app.py`, `requirements.txt`,
   `render.yaml` e la cartella `templates`.
2. In Render seleziona **New > Blueprint** e collega quel repository.
3. Conferma la creazione del servizio gratuito. Render installerà i pacchetti
   e avvierà l'app automaticamente.
4. Usa l'indirizzo `*.onrender.com` mostrato da Render per aprire il sito.

Per provarla sul computer, installa le dipendenze con
`pip install -r requirements.txt` e avvia `flask --app app run`; poi apri
<http://127.0.0.1:5000>.

Il servizio usa l'archivio pubblico Meteotrentino al momento della richiesta.
Nel piano gratuito Render può sospendersi quando inattivo; la prima richiesta
successiva può impiegare più tempo.
