/* SPDX-License-Identifier: GPL-2.0 */
/* Derived from scx_simple's loader, copyright (c) 2022 Meta Platforms, Inc.,
 * Tejun Heo and David Vernet. See the accompanying BPF source. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <getopt.h>
#include <errno.h>
#include <limits.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <scx/common.h>
#include "scx_phase.h"
#include "scx_phase.bpf.skel.h"

static volatile sig_atomic_t exit_req;
static bool verbose;
struct writer { FILE *file; __u64 received; int error; };

static void on_signal(int sig) { (void)sig; exit_req = 1; }
static int libbpf_log(enum libbpf_print_level level, const char *fmt, va_list args)
{
	return level == LIBBPF_DEBUG && !verbose ? 0 : vfprintf(stderr, fmt, args);
}

static __u64 number(const char *s, __u64 low, __u64 high)
{
	char *end;
	__u64 x;
	errno = 0;
	x = strtoull(s, &end, 10);
	if (*s < '0' || *s > '9' || *end || errno || x < low || x > high) {
		fprintf(stderr, "Invalid number '%s' (expected %llu..%llu)\n", s, low, high);
		exit(1);
	}
	return x;
}

static FILE *open_output(const char *path)
{
	FILE *f = fopen(path, "wx"); /* Never silently overwrite experiment data. */
	if (!f) { perror(path); exit(1); }
	return f;
}

static int receive(void *context, void *data, size_t size)
{
	struct writer *w = context;
	const struct phase_event *e = data;
	if (size != sizeof(*e)) { w->error = 1; return -EINVAL; }
	if (fprintf(w->file,
		"%llu,%u,%u,%llu,%llu,%llu,%u,%u,%u,%u,%u,%llu,%llu,%u,%u,%llu\n",
		e->time_ns, e->tid, e->event, e->runtime_ns, e->min_flt, e->maj_flt,
		e->phase, e->burst_phase, e->short_streak, e->mem_high, e->mem_low,
		e->window_faults, e->window_cpu_ns, e->boosted, e->window_seq, e->granted_slice_ns) < 0) {
		w->error = 1;
		return -EIO;
	}
	w->received++;
	return 0;
}

static int read_stats(struct scx_phase *s, __u64 *result, __u64 *cpu, int n)
{
	memset(result, 0, ST_COUNT * sizeof(*result));
	for (__u32 key = 0; key < ST_COUNT; key++) {
		if (bpf_map_lookup_elem(bpf_map__fd(s->maps.stats), &key, cpu))
			return -1;
		for (int i = 0; i < n; i++) result[key] += cpu[i];
	}
	return 0;
}

int main(int argc, char **argv)
{
	enum { BURST = 256, CONFIRM, WINDOW, FAULTS, BOOST, NO_MEMORY, TID,
	       EVENTS, STATUS, READY };
	static const struct option opts[] = {
		{"burst-us",1,0,BURST}, {"confirm",1,0,CONFIRM},
		{"window-us",1,0,WINDOW}, {"faults",1,0,FAULTS},
		{"boost-us",1,0,BOOST}, {"no-memory",0,0,NO_MEMORY},
		{"trace-tid",1,0,TID}, {"events",1,0,EVENTS},
		{"status",1,0,STATUS}, {"ready-file",1,0,READY},
		{"verbose",0,0,'v'}, {"help",0,0,'h'}, {0,0,0,0}
	};
	struct phase_config config = PHASE_DEFAULTS;
	const char *event_path = NULL, *status_path = NULL, *ready_path = NULL;
	struct writer writer = {0};
	struct scx_phase *skel;
	struct bpf_link *link;
	struct ring_buffer *ring = NULL;
	__u32 tid = 0;
	__u64 stats[ST_COUNT] = {0}, *percpu, ecode;
	int opt, n, status = 0;

	while ((opt = getopt_long(argc, argv, "vh", opts, NULL)) != -1) {
		switch (opt) {
		case BURST: config.burst_ns = number(optarg, 1, 1000000) * 1000; break;
		case CONFIRM: config.confirm = number(optarg, 1, 64); break;
		case WINDOW: config.window_ns = number(optarg, 1, 1000000) * 1000; break;
		case FAULTS: config.fault_threshold = number(optarg, 1, 1000000); break;
		case BOOST: config.boost_ns = number(optarg, 0, 100000) * 1000; break;
		case NO_MEMORY: config.memory_enabled = 0; break;
		case TID: tid = number(optarg, 1, INT_MAX); break;
		case EVENTS: event_path = optarg; break;
		case STATUS: status_path = optarg; break;
		case READY: ready_path = optarg; break;
		case 'v': verbose = true; break;
		case 'h':
			printf("Usage: %s [options]\n"
			       "--burst-us N    Short/long boundary (uncalibrated default 3000)\n"
			       "--confirm N     Hysteresis count (default 3)\n"
			       "--window-us N   CPU-time fault window (default 20000)\n"
			       "--faults N      Minor+major count per nominal window (default 128)\n"
			       "--boost-us N    Virtual-time offset; 0 disables preference (default 500)\n"
			       "--no-memory     Disable fault-based classification and 40-ms slices\n"
			       "Slices: 20 ms normally; 40 ms for PH_MEMORY.\n"
			       "--trace-tid N --events PATH   Record one thread's events to CSV\n"
			       "--status PATH   Write final counters/configuration as JSON\n"
			       "--ready-file PATH   Create after successful attach\n"
			       "-v verbose libbpf; -h help. All output paths must be new.\n",
			       argv[0]);
			return 0;
		default: return 1;
		}
	}
	if (optind != argc || (!!tid != !!event_path)) {
		fprintf(stderr, "No positional arguments; --events and --trace-tid must be paired.\n");
		return 1;
	}
	/* This is an experiment loader: no automatic restart across a broken trial. */
	n = libbpf_num_possible_cpus();
	if (n <= 0 || !(percpu = calloc(n, sizeof(*percpu)))) return 1;
	libbpf_set_print(libbpf_log);
	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	if (event_path) {
		writer.file = open_output(event_path);
		setvbuf(writer.file, NULL, _IOFBF, 1 << 20);
		fputs("time_ns,tid,event,runtime_ns,min_flt,maj_flt,phase,burst_phase,short_streak,mem_high,mem_low,window_faults,window_cpu_ns,boosted,window_seq,granted_slice_ns\n", writer.file);
	}
	skel = SCX_OPS_OPEN(phase_ops, scx_phase);
	skel->rodata->cfg = config;
	skel->rodata->trace_tid = tid;
	SCX_OPS_LOAD(skel, phase_ops, scx_phase, uei);
	if (event_path) {
		ring = ring_buffer__new(bpf_map__fd(skel->maps.events), receive, &writer, NULL);
		SCX_BUG_ON(!ring, "cannot open event ring buffer");
	}
	link = SCX_OPS_ATTACH(skel, phase_ops, scx_phase);
	printf("READY normal_slice_ns=%llu memory_slice_ns=%llu burst_ns=%llu window_ns=%llu faults=%llu confirm=%u boost_ns=%llu memory=%u\n",
	       (__u64)PH_NORMAL_SLICE_NS, (__u64)PH_MEMORY_SLICE_NS, config.burst_ns, config.window_ns,
	       config.fault_threshold, config.confirm, config.boost_ns, config.memory_enabled);
	fflush(stdout);
	if (ready_path) {
		FILE *f = open_output(ready_path);
		fprintf(f, "%d\n", getpid());
		if (fclose(f)) { perror(ready_path); exit_req = status = 1; }
	}
	while (!exit_req && !UEI_EXITED(skel, uei)) {
		if (ring) {
			int ret = ring_buffer__poll(ring, 100);
			if ((ret < 0 && ret != -EINTR) || writer.error) { status = 1; break; }
		} else {
			usleep(100000);
		}
	}
	if (!exit_req) status = 1; /* Unexpected detach invalidates an experiment. */
	bpf_link__destroy(link);
	if (ring) {
		int ret;
		do { ret = ring_buffer__consume(ring); } while (ret > 0 && !writer.error);
		if (ret < 0 || writer.error) status = 1;
	}
	if (read_stats(skel, stats, percpu, n)) { perror("statistics"); status = 1; }
	if (writer.file && fclose(writer.file)) status = 1;
	if (stats[ST_DROPPED] || stats[ST_MISSING] || stats[ST_EVENTS] != writer.received)
		status = 1;
	ecode = UEI_REPORT(skel, uei);
	if (status_path) {
		FILE *f = open_output(status_path);
		fprintf(f, "{\"ok\":%s,\"local\":%llu,\"shared\":%llu,\"boosts\":%llu,"
			"\"transitions\":%llu,\"emitted\":%llu,\"received\":%llu,\"dropped\":%llu,"
			"\"missing_state\":%llu,\"exit_code\":%llu,\"slice_ns\":%llu,"
			"\"memory_slice_ns\":%llu,\"memory_slice_grants\":%llu,"
			"\"config\":{\"burst_us\":%llu,\"confirm\":%u,\"window_us\":%llu,"
			"\"faults\":%llu,\"boost_us\":%llu,\"memory\":%s}}\n",
			status ? "false" : "true", stats[ST_LOCAL], stats[ST_SHARED], stats[ST_BOOST],
			stats[ST_TRANSITIONS], stats[ST_EVENTS], writer.received, stats[ST_DROPPED],
			stats[ST_MISSING], ecode, (__u64)PH_NORMAL_SLICE_NS,
			(__u64)PH_MEMORY_SLICE_NS, stats[ST_MEMORY_SLICE],
			config.burst_ns / 1000, config.confirm, config.window_ns / 1000,
			config.fault_threshold, config.boost_ns / 1000,
			config.memory_enabled ? "true" : "false");
		if (fclose(f)) status = 1;
	}
	fprintf(stderr, "events=%llu dropped=%llu missing=%llu status=%d\n",
		writer.received, stats[ST_DROPPED], stats[ST_MISSING], status);
	ring_buffer__free(ring);
	scx_phase__destroy(skel);
	free(percpu);
	return status;
}
