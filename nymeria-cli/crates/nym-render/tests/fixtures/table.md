The three runtime shapes compare like this:

| Shape | Database | Event bus | Notes |
| :--- | :---: | ---: | --- |
| Slim | SQLite | in-memory | one process, **no Docker** |
| Docker | PostgreSQL | Redis | containers for api, worker, mcp |
| Single container | SQLite | in-memory | slim inside one image; see `docker-compose.single.yml` |
A line straight after the table ends it.

| a | b |
|---|---|
| 1 | 2 |

Done.
