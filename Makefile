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

.PHONY: all stage install deb ota venv venv-tts piper-model vosk-model

# Every file of the product, at its path on the unit. `make install`, the DEB and, through the DEB,
# the OTA package all take their files from here, so they cannot drift apart
# (../rb-platform/docs/packaging.md). What a builder may edit goes to defaults/ only:
# install-defaults.sh copies it to its place when the unit has none.
DESTDIR ?=
APP := $(DESTDIR)$(VENV_DIR)
stage:
	mkdir -p $(APP)/bin $(APP)/defaults $(DESTDIR)/opt/stratux $(DESTDIR)/lib/systemd/system
	install -m 755 $(filter-out rbvoice.sh,$(wildcard *.sh)) $(APP)/bin/
	install -m 644 $(wildcard *.py) $(APP)/bin/
	install -m 644 rbvoice.sh rbvoice.conf rbvoice-aircraft-rules.json rbvoice-llm-whitelist.json \
		$(wildcard rbvoice-cases.*.json) $(APP)/defaults/
	# make -C $(VENV_DIR) venv vosk-model piper-model
	install -m 644 Makefile $(APP)/
	install -m 644 ota/voiceia.version $(DESTDIR)/opt/stratux/
	install -m 644 rbvoice.service $(DESTDIR)/lib/systemd/system/

install: stage
	$(VENV_DIR)/bin/install-defaults.sh
	systemctl daemon-reload
	systemctl enable rbvoice.service

# rbvoice-<release>-all.deb and dist/voiceia-<number>-<date>.tgz
VERSION = $(shell scripts/getversion.sh)
DEB_STAGE := build/deb
deb:
	rm -rf $(DEB_STAGE)
	$(MAKE) stage DESTDIR=$(DEB_STAGE)
	mkdir -p $(DEB_STAGE)/DEBIAN dist
	sed 's/^Version: .*/Version: $(VERSION)/' debian/control.dpkg > $(DEB_STAGE)/DEBIAN/control
	for f in preinst postinst prerm; do install -m 755 debian/$$f.dpkg $(DEB_STAGE)/DEBIAN/$$f || exit 1; done
	dpkg-deb --root-owner-group -Zxz -b $(DEB_STAGE) dist/rbvoice-$(VERSION)-all.deb

ota: deb
	ota/build_ota.sh dist/rbvoice-$(VERSION)-all.deb dist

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
