HOST=192.168.1.151
USER=xlh
PASSWORD=xlh
SERVICE=xlh_xbox_opcua.service

run:
	bash xbox_opcua.sh

controllers:
	uv run python src/xbox_controller.py --list

# trace axis events and check kernel vs. reader after each stick release
trace:
	uv run python tools/trace_axes.py

build:
	sudo rm -rf .venv && sudo rm -rf uv.lock && uv sync

update:
	uv lock --upgrade && uv sync

status:
	sudo systemctl status ${SERVICE}

start:
	sudo systemctl start ${SERVICE}

stop:
	sudo systemctl stop ${SERVICE}

restart:
	sudo systemctl restart ${SERVICE}

enable:
	sudo systemctl enable ${SERVICE}

disable:
	sudo systemctl disable ${SERVICE}

reload:
	sudo systemctl daemon-reload

log:
	journalctl -xeu ${SERVICE} -f

log_all:
	journalctl -f

ssh_dev: ssh_upload
	 sshpass -p "${PASSWORD}" ssh "${USER}@${HOST}" "$(MAKE) -C ~/xemax/xbox_opcua restart"

ssh_upload:
	sshpass -p "${PASSWORD}" rsync -av --delete -e "ssh -o StrictHostKeyChecking=no" \
		--exclude .venv \
		--exclude .idea \
		--exclude .git \
		--exclude codesys \
		--exclude uv.lock \
		--exclude __pycache__ \
		./ ${USER}@${HOST}:xemax/xbox_opcua

# files copied from Windows carry their «downloaded from the internet» mark as file:Zone.Identifier
zone:
	find . -name "*Zone.Identifier" -type f -delete
