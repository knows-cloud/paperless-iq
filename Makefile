.PHONY: check check-backend check-frontend

check:
	@scripts/check.sh

check-backend:
	@scripts/check.sh backend

check-frontend:
	@scripts/check.sh frontend
