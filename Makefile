.PHONY: serve test verify build-web acceptance demo clean-local

serve:
	python3 -m codeatlas serve

demo:
	python3 -m codeatlas demo

test:
	python3 -m unittest discover -s tests -v

verify:
	./scripts/verify_all.sh

build-web:
	cd web && pnpm build

acceptance:
	python3 scripts/export_acceptance.py

clean-local:
	rm -rf data/codeatlas.sqlite3 data/codeatlas.sqlite3-shm data/codeatlas.sqlite3-wal
