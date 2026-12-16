CC ?= cc
CFLAGS ?= -O2
OUT ?= build

$(OUT)/app: app.c
	mkdir -p $(OUT)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $(OUT)/app app.c
