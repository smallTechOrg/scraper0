"""The local runner agent (`scraper0 agent …`): pairs with scraper0, claims browser jobs and runs them in a dedicated
Chrome profile on this machine (spec/local-runner.md).

It never opens a database and has no AI client: nothing here may import scraper0.db, scraper0.bootstrap,
scraper0.core.llm or scraper0.services.*. Cookies, credential headers and the runner token stay on this machine.
"""
PROTOCOL = 1
