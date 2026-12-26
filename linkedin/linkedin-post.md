# EstateAgent — LinkedIn Post

I built **EstateAgent**, an AI CRM for property dealers — in Python. 🏠

Property dealers juggle listings, clients and viewings across notebooks and
chat threads. EstateAgent brings it into one dashboard:

🎯 Smart matching — every client gets ranked properties by budget, area,
rooms and type, with the reasons shown for each match
🔥 Explainable lead score — matching stock, viewings, pipeline stage and
recency, so dealers know which client is serious
📋 Clients pipeline — new → viewing → negotiation → deal
✍️ AI listing descriptions — professional copy in one click
💬 Ready client messages in English and Roman Urdu
📅 Viewings scheduling and pipeline analytics

Built with Python + FastAPI, JWT auth, multi-dealer isolation, SQLite /
PostgreSQL, Docker, and a responsive web UI served by the same Python app —
it runs on a phone browser too.

Honest tech note: descriptions are template-based by default and use an LLM
only when an API key is configured. Messages are copy-ready text; WhatsApp
sending via the official Cloud API is on the roadmap. The demo agency and
its listings/clients are clearly-labeled sample data.

The attached video is a captioned walkthrough built from real screenshots of
the running app.

GitHub: https://github.com/httpsasad/estate-agent

#Python #FastAPI #AI #CRM #RealEstate #PropTech #BuildInPublic
