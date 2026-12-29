Collecta: Render + Neon

New installation
1) Create a free Neon Postgres database and copy its connection string.
2) On Render choose New > Blueprint and connect this repository.
3) When asked, paste the Neon connection string as DATABASE_URL, and deploy.
4) Open the address and complete the setup screen.

Existing installation
1) In Neon, create a backup branch.
2) On Render, choose Manual Deploy > Deploy latest commit.
3) The database is brought up to date by itself at the first start. Nothing in it is removed.
