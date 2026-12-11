BUILD_DIR := .work/macos
APPLICATIONS_DIR ?= /Applications
APP := $(BUILD_DIR)/FreeHandSandbox.app
CONTENTS := $(APP)/Contents
RUNTIME := $(CONTENTS)/Resources
TARGET := $(shell uname -m)-apple-macos12.0

.PHONY: app install

app: $(CONTENTS)/MacOS/FreeHandSandbox $(CONTENTS)/Info.plist $(RUNTIME)/AppIcon.icns \
	$(RUNTIME)/bin/fhs $(RUNTIME)/config.toml $(RUNTIME)/fhs/fhs.py \
	$(RUNTIME)/fhs/network.py $(RUNTIME)/fhs/policy.py
	/usr/bin/codesign --force --sign - "$(APP)"

$(CONTENTS)/MacOS/FreeHandSandbox: macos/main.swift
	/usr/bin/install -d "$(@D)"
	/usr/bin/swiftc -target $(TARGET) -module-cache-path "$(BUILD_DIR)/SwiftModuleCache" -O "$<" -o "$@"

$(CONTENTS)/Info.plist: macos/Info.plist
	/usr/bin/plutil -lint "$<"
	/usr/bin/install -d "$(@D)"
	/usr/bin/install -m 644 "$<" "$@"

$(RUNTIME)/bin/fhs: bin/fhs
	/usr/bin/install -d "$(@D)"
	/usr/bin/install -m 755 "$<" "$@"

$(RUNTIME)/AppIcon.icns: macos/AppIcon.icns
	/usr/bin/install -d "$(@D)"
	/usr/bin/install -m 644 "$<" "$@"

$(RUNTIME)/%: %
	/usr/bin/install -d "$(@D)"
	/usr/bin/install -m 644 "$<" "$@"

install: app
	/bin/sh macos/install.sh "$(APP)" "$(APPLICATIONS_DIR)"
