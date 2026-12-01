# Purchasing Assistant PoC

A small, local proof of concept:
- Flask provides the browser interface and API.
- Python performs exact lookups and price calculations against a mock Excel workbook.
- Ollama/Qwen explains the results and can also chat normally.
- Chats are saved in `data/chats.db`, so they're still there after a restart.
- If the AI model is unavailable, data questions still get a plain answer straight from the workbook.
- No cloud AI, API keys or live SAP connection.

## Requirements
- Windows
- Python 3.10+
- Ollama installed and running
- Your Ollama model named `qwen-purchasing` (see `Modelfile`)

## Run it
Open PowerShell in this folder:

```powershell
python -m pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000 in your browser.

Check that the model is there with:
```powershell
ollama list
```

## Example questions
- Find material 482910-A
- Show materials for vendor V1001
- Show open purchase orders
- Show overdue purchase orders
- What's on PO 4500012066?
- Find price increases above 5%
- What is this used for? (after a lookup)

## Notes for IT
- **Login:** there's none yet. Replace `get_current_user()` in `app.py` with company sign-in. Chats are already saved per user.
- **SAP data:** replace `load_data()` in `app.py` so it returns the same three tables as the workbook (Materials, PriceHistory, OpenPOs).
- **Hosting:** run behind an approved internal web server with HTTPS, rather than Flask's built-in server.

## Important limitations
This is a demonstration using fictional sample data. It is read-only and not connected to SAP/IRIS. Python does the matching and calculations; the AI only explains the results. Don't load confidential company data until IT approves the setup.
