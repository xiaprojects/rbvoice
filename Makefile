VENV_DIR := /opt/addons/rbvoice
PYTHON := $(VENV_DIR)/bin/python
PIP := $(VENV_DIR)/bin/pip

# ---- VOSK ----
MODEL_DIR := $(VENV_DIR)/vosk-models
VOICELANG ?= it
MODEL ?= vosk-model-$(VOICELANG)-0.22
MODEL_ZIP := $(MODEL).zip
MODEL_URL := https://alphacephei.com/vosk/models/$(MODEL_ZIP)

# ---- Piper ----
PIPER_DIR := $(VENV_DIR)/piper-models
PIPER_VOICE ?= it/it_IT/paola/medium/it_IT-paola-medium
PIPER_BASE_URL := https://huggingface.co/rhasspy/piper-voices/resolve/main
PIPER_ONNX := $(PIPER_VOICE).onnx
PIPER_JSON := $(PIPER_VOICE).onnx.json
PIPER_ONNX_FILENAME := $(shell basename $(PIPER_ONNX))
PIPER_JSON_FILENAME := $(shell basename $(PIPER_JSON))

all:
	echo Makefile options

# The switches of the voice functions (features.py). A new installation speaks alerts and nothing
# else; an aircraft that already runs rbvoice keeps what it did. Runs before `install` copies
# rbvoice.sh, which is how it tells the two apart. An existing file is never touched.
RB_DIR := /boot/firmware/rb
install-conf:
	@if [ -f $(RB_DIR)/rbvoice.conf ]; then \
		echo "$(RB_DIR)/rbvoice.conf kept"; \
	elif [ -f $(VENV_DIR)/bin/rbvoice.sh ]; then \
		sed 's/^\(TTS\|VR\|RECORDER\)=.*/\1=on/' rbvoice.conf > $(RB_DIR)/rbvoice.conf; \
		echo "$(RB_DIR)/rbvoice.conf: all on, as before"; \
	else \
		cp rbvoice.conf $(RB_DIR)/rbvoice.conf; \
		echo "$(RB_DIR)/rbvoice.conf: new installation"; \
	fi

install: install-conf
	# binaries
	mkdir -p $(VENV_DIR)/bin
	cp -f *.sh $(VENV_DIR)/bin/
	cp -f *.py $(VENV_DIR)/bin/
	cp -f ota/voiceia.version /opt/stratux
	test -f /boot/firmware/rb/rbvoice-aircraft-rules.json || cp -f rbvoice-aircraft-rules.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-llm-whitelist.json || cp -f rbvoice-llm-whitelist.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-cases.it.json || cp -f rbvoice-cases.it.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-cases.fr.json || cp -f rbvoice-cases.fr.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-cases.en.json || cp -f rbvoice-cases.en.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-cases.es.json || cp -f rbvoice-cases.es.json /boot/firmware/rb
	test -f /boot/firmware/rb/rbvoice-cases.de.json || cp -f rbvoice-cases.de.json /boot/firmware/rb
	chmod 755 $(VENV_DIR)/bin/*.sh
	cp rbvoice.service /lib/systemd/system
	systemctl daemon-reload
	systemctl enable rbvoice.service

# Optional: rb-llm on this same Pi (docs/llm-integration.md, Phase 5). Needs rb-llm checked out at
# RBLLM_DIR with `make llama model` done there, and `make install` done here first. rbvoice does not
# depend on rb-llm's units: with rb-llm down, rbvoice answers as without it.
RBLLM_DIR ?= ../rb-llm
install-llm-colocated:
	$(MAKE) -C $(RBLLM_DIR) install
	# 3 engine threads leave a core to Vosk; status comes from the local RB-01
	sed -i 's|^THREADS=.*|THREADS=3|; s|^RBLLM_RB_URL=.*|RBLLM_RB_URL=http://127.0.0.1|' /etc/default/rb-llm
	sed -i 's|^LLMMODE=.*|LLMMODE=ask|; s|^LLMURL=.*|LLMURL=http://127.0.0.1:8091|' $(VENV_DIR)/bin/rbvoice.sh
	systemctl restart rb-llm-engine rb-llm rbvoice

piper-model:
	mkdir -p $(PIPER_DIR)
	wget -O $(PIPER_DIR)/$(PIPER_ONNX_FILENAME) $(PIPER_BASE_URL)/$(PIPER_ONNX)
	wget -O $(PIPER_DIR)/$(PIPER_JSON_FILENAME) $(PIPER_BASE_URL)/$(PIPER_JSON)

vosk-model:
	mkdir -p $(MODEL_DIR)
	cd $(MODEL_DIR) && \
	wget -O $(MODEL_ZIP) $(MODEL_URL) && \
	unzip -o $(MODEL_ZIP) && \
	rm -f $(MODEL_ZIP)
venv:
	mkdir -p $(VENV_DIR)
	python3 -m venv $(VENV_DIR)
	$(PYTHON) -m pip install --upgrade pip
	$(PIP) install text2num
	$(PIP) install vosk
	$(PIP) install piper-tts
	chown pi $(VENV_DIR)

# Spoken alerts only: no Vosk, no text2num, no speech model (RBP-001-20)
venv-tts:
	mkdir -p $(VENV_DIR)
	python3 -m venv $(VENV_DIR)
	$(PYTHON) -m pip install --upgrade pip
	$(PIP) install requests
	$(PIP) install piper-tts
	chown pi $(VENV_DIR)

install-dependencies-standalone:
	apt -y install sox

install-dependencies-bluetooth:
	apt -y install bluetoothalsa

install-dependencies-android:
	apt -y install pipewire

install-asoundrc:
	cp asoundrc $$HOME/.asoundrc
