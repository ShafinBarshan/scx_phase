/* SPDX-License-Identifier: GPL-2.0 */
/* Small Linux workload generator. Buffers/logs are prepared before the start
 * handshake. Nothing tells the scheduler which phase this program is running. */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>
#include <signal.h>
#include <time.h>
#include <inttypes.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/syscall.h>

#define MAX_PHASES 64
#define MAX_JOBS 200000
struct spec { char kind[24]; unsigned ms, burst_us, period_us, jitter, expected; };
struct record {
	uint64_t start, end, cpu, minor, major, units, offered, completed, skipped, missed;
};
struct job { unsigned phase; uint64_t id, release, start, end, cpu; };
static volatile sig_atomic_t stop;
static volatile uint64_t sink;
static uint64_t units, random_seed = 1;
static unsigned nr_jobs;
static struct job *jobs;

static void on_signal(int sig) { (void)sig; stop = 1; }
static void die(const char *msg) { perror(msg); exit(1); }
static uint64_t clock_ns(clockid_t clock)
{
	struct timespec t;
	if (clock_gettime(clock, &t)) die("clock_gettime");
	return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
static uint64_t wall(void) { return clock_ns(CLOCK_MONOTONIC); }
static uint64_t cpu(void) { return clock_ns(CLOCK_THREAD_CPUTIME_ID); }
static void wait_until(uint64_t at)
{
	struct timespec t = { .tv_sec = at / 1000000000, .tv_nsec = at % 1000000000 };
	int ret;
	do { ret = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &t, NULL); }
	while (ret == EINTR && !stop);
	if (ret && ret != EINTR) { errno = ret; die("clock_nanosleep"); }
}
static void burn(uint64_t ns)
{
	uint64_t end = cpu() + ns, x = sink + 1;
	do {
		for (unsigned j = 0; j < 256; j++) x = x * 1664525 + 1013904223;
		units += 256;
	} while (!stop && cpu() < end);
	sink = x;
}
static uint64_t budget(const struct spec *s, uint64_t id)
{
	/* Deterministic per offered job; skipped releases don't shift randomness. */
	uint64_t x = random_seed ^ (id * 0x9e3779b97f4a7c15ULL);
	x ^= x >> 30; x *= 0xbf58476d1ce4e5b9ULL; x ^= x >> 27;
	int pct = 100 + (int)(x % (2 * s->jitter + 1)) - (int)s->jitter;
	return (uint64_t)s->burst_us * 1000 * pct / 100;
}
static FILE *output(const char *dir, const char *name)
{
	char path[4096];
	if (snprintf(path, sizeof(path), "%s/%s", dir, name) >= (int)sizeof(path)) {
		fprintf(stderr, "Output path too long\n"); exit(1);
	}
	FILE *f = fopen(path, "wx");
	if (!f) die(path);
	return f;
}
static unsigned number(const char *s, unsigned low, unsigned high)
{
	char *end;
	errno = 0;
	unsigned long x = strtoul(s, &end, 10);
	if (*s < '0' || *s > '9' || *end || errno || x < low || x > high) {
		fprintf(stderr, "Invalid integer: %s\n", s); exit(1);
	}
	return x;
}

int main(int argc, char **argv)
{
	const char *plan = NULL, *dir = NULL;
	unsigned mib = 32, n = 0;
	int wait = 0;
	struct spec specs[MAX_PHASES];
	struct record results[MAX_PHASES] = {0};
	char line[256];
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--wait")) { wait = 1; continue; }
		if (!strcmp(argv[i], "--help")) {
			puts("workload --plan PLAN.csv --out EXISTING_DIR [--wait] [--seed N] [--buffer-mib N]");
			puts("Plan: kind,duration_ms,burst_us,period_us,jitter_pct,expected");
			return 0;
		}
		if (i + 1 == argc) { fprintf(stderr, "Missing option value\n"); return 1; }
		if (!strcmp(argv[i], "--plan")) plan = argv[++i];
		else if (!strcmp(argv[i], "--out")) dir = argv[++i];
		else if (!strcmp(argv[i], "--seed")) random_seed = number(argv[++i], 1, 1000000000);
		else if (!strcmp(argv[i], "--buffer-mib")) mib = number(argv[++i], 1, 512);
		else { fprintf(stderr, "Unknown option %s\n", argv[i]); return 1; }
	}
	if (!plan || !dir) { fprintf(stderr, "--plan and --out are required\n"); return 1; }
	FILE *f = fopen(plan, "r");
	if (!f) die(plan);
	if (!fgets(line, sizeof(line), f) || strcmp(line, "kind,duration_ms,burst_us,period_us,jitter_pct,expected\n")) {
		fprintf(stderr, "Invalid plan header\n"); return 1;
	}
	while (fgets(line, sizeof(line), f)) {
		if (n == MAX_PHASES) { fprintf(stderr, "Too many phases\n"); return 1; }
		struct spec *s = &specs[n];
		if (sscanf(line, "%23[^,],%u,%u,%u,%u,%u", s->kind, &s->ms, &s->burst_us,
			   &s->period_us, &s->jitter, &s->expected) != 6 ||
		    !s->ms || s->ms > 3600000 || s->burst_us > 1000000 ||
		    s->period_us > 10000000 || s->jitter > 90 || s->expected > 3) {
			fprintf(stderr, "Invalid phase row: %s", line); return 1;
		}
		if (strcmp(s->kind, "compute") && strcmp(s->kind, "periodic") &&
		    strcmp(s->kind, "fault_churn") && strcmp(s->kind, "resident") &&
		    strcmp(s->kind, "first_touch")) {
			fprintf(stderr, "Unknown workload kind: %s\n", s->kind); return 1;
		}
		if (!strcmp(s->kind, "periodic") && (!s->period_us || !s->burst_us)) return 1;
		n++;
	}
	fclose(f);
	if (!n) return 1;

	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	jobs = calloc(MAX_JOBS, sizeof(*jobs));
	if (!jobs) die("job records");
	/* Force private writable pages now, before measurement/attachment. */
	volatile unsigned char *jbytes = (volatile unsigned char *)jobs;
	for (size_t i = 0; i < MAX_JOBS * sizeof(*jobs); i += 4096) jbytes[i] = 0;
	size_t bytes = (size_t)mib * 1024 * 1024;
	long page = sysconf(_SC_PAGESIZE);
	if (page <= 0) return 1;
	unsigned char *resident = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
				     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	unsigned char *fresh = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
				  MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (resident == MAP_FAILED || fresh == MAP_FAILED) die("mmap");
	int no_huge_ok = !madvise(resident, bytes, MADV_NOHUGEPAGE);
	no_huge_ok &= !madvise(fresh, bytes, MADV_NOHUGEPAGE);
	for (size_t i = 0; i < bytes; i += (size_t)page) resident[i] = 1;
	/* Resolve clock/resource paths before the start barrier. */
	struct rusage ru;
	if (getrusage(RUSAGE_THREAD, &ru)) die("getrusage");
	(void)cpu(); (void)wall();
	printf("READY %ld\n", syscall(SYS_gettid));
	fflush(stdout);
	if (wait && getchar() == EOF) { fprintf(stderr, "Start barrier closed\n"); return 1; }

	unsigned completed_phases = 0;
	for (unsigned i = 0; i < n && !stop; i++) {
		struct spec *s = &specs[i];
		struct record *r = &results[i];
		struct rusage before, after;
		if (getrusage(RUSAGE_THREAD, &before)) die("getrusage");
		uint64_t initial_cpu = cpu(), initial_units = units;
		r->start = wall();
		uint64_t end = r->start + (uint64_t)s->ms * 1000000;
		if (!strcmp(s->kind, "periodic")) {
			uint64_t period = (uint64_t)s->period_us * 1000;
			uint64_t id = 0, release = r->start;
			while (!stop && release < end) {
				if (nr_jobs == MAX_JOBS) { fprintf(stderr, "Job buffer full; shorten plan\n"); return 1; }
				wait_until(release);
				if (stop) break;
				struct job *j = &jobs[nr_jobs++];
				j->phase = i; j->id = id; j->release = release;
				j->start = wall();
				uint64_t c = cpu();
				burn(budget(s, id));
				j->cpu = cpu() - c;
				j->end = wall();
				r->completed++;
				if (j->end > release + period) r->missed++;
				id++; release += period;
				/* Skip expired releases explicitly; never hide them in p99. */
				while (release < j->end && release < end) {
					r->skipped++; id++; release += period;
				}
			}
			r->offered = r->completed + r->skipped;
		} else if (!strcmp(s->kind, "compute")) {
			while (!stop && wall() < end) burn(1000000);
		} else {
			int fault = strcmp(s->kind, "resident") != 0;
			int once = !strcmp(s->kind, "first_touch");
			volatile unsigned char *buf = fault ? fresh : resident;
			size_t stride = fault ? (size_t)page : 64, pos = 0;
			if (fault && madvise(fresh, bytes, MADV_DONTNEED)) die("madvise discard");
			while (!stop && wall() < end) {
				for (unsigned k = 0; k < 64 && pos < bytes; k++, pos += stride) {
					buf[pos] = (unsigned char)(buf[pos] + 1);
					units++;
				}
				if (pos == bytes) {
					if (once) break;
					pos = 0;
					if (fault && madvise(fresh, bytes, MADV_DONTNEED)) die("madvise discard");
				}
			}
		}
		r->end = wall();
		r->cpu = cpu() - initial_cpu;
		if (getrusage(RUSAGE_THREAD, &after)) die("getrusage");
		r->minor = after.ru_minflt - before.ru_minflt;
		r->major = after.ru_majflt - before.ru_majflt;
		r->units = units - initial_units;
		completed_phases++;
	}
	/* Write after the final measured phase; disk I/O doesn't define bursts. */
	f = output(dir, "phases.csv");
	fputs("phase_id,kind,expected,start_ns,end_ns,cpu_ns,min_flt,maj_flt,work_units,offered,completed,skipped,deadline_misses\n", f);
	for (unsigned i = 0; i < completed_phases; i++) {
		struct record *r = &results[i];
		fprintf(f, "%u,%s,%u,%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64"\n",
			i, specs[i].kind, specs[i].expected, r->start, r->end, r->cpu,
			r->minor, r->major, r->units, r->offered, r->completed, r->skipped, r->missed);
	}
	if (fclose(f)) die("phases.csv");
	f = output(dir, "jobs.csv");
	fputs("phase_id,job_id,release_ns,start_ns,end_ns,cpu_ns\n", f);
	for (unsigned i = 0; i < nr_jobs; i++) {
		struct job *j = &jobs[i];
		fprintf(f, "%u,%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64",%"PRIu64"\n",
			j->phase, j->id, j->release, j->start, j->end, j->cpu);
	}
	if (fclose(f)) die("jobs.csv");
	f = output(dir, "workload.json");
	fprintf(f, "{\"tid\":%ld,\"page_size\":%ld,\"buffer_mib\":%u,\"seed\":%"PRIu64",\"no_hugepage_advice_ok\":%s,\"interrupted\":%s,\"phases\":%u}\n",
		syscall(SYS_gettid), page, mib, random_seed, no_huge_ok ? "true" : "false", stop ? "true" : "false", completed_phases);
	if (fclose(f)) die("workload.json");
	munmap(resident, bytes); munmap(fresh, bytes); free(jobs);
	return 0;
}
