CC ?= cc
CFLAGS ?= -O2 -g -Wall -Wextra -Werror
.PHONY: all test clean install-scheduler
all: build/test_model build/workload
build:
	mkdir -p build
build/test_model: test_model.c scx_phase.h | build
	$(CC) $(CFLAGS) $< -o $@
build/workload: workload.c | build
	$(CC) $(CFLAGS) $< -o $@
test: all
	./build/test_model
	python3 -m unittest test_scripts -v
install-scheduler:
	python3 install_scheduler.py "$(LINUX_TREE)"
clean:
	rm -f build/test_model build/workload
