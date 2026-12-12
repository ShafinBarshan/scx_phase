/* SPDX-License-Identifier: GPL-2.0 */
#ifndef SCX_PHASE_H
#define SCX_PHASE_H
/* Include linux/types.h or scx/common.bpf.h before this shared header. */
enum phase_kind { PH_UNKNOWN, PH_INTERACTIVE, PH_COMPUTE, PH_MEMORY, PHASE_COUNT };
enum event_kind { EV_ENABLE, EV_WAKE, EV_RUN, EV_TICK, EV_STOP, EV_SLEEP, EV_ENQUEUE,
	EV_LOCAL, EV_REFILL };
enum stat_kind { ST_LOCAL, ST_SHARED, ST_BOOST, ST_TRANSITIONS, ST_EVENTS,
	ST_DROPPED, ST_MISSING, ST_MEMORY_SLICE, ST_COUNT };

#define PH_NORMAL_SLICE_NS 20000000ULL
#define PH_MEMORY_SLICE_NS 40000000ULL

struct phase_config {
	__u64 burst_ns;        /* A complete burst < this is short. */
	__u64 window_ns;       /* Nominal amount of CPU time in a fault window. */
	__u64 fault_threshold; /* Fault count normalized to window_ns. */
	__u64 boost_ns;        /* Virtual time, at reference weight 100. */
	__u32 confirm;         /* Consecutive short bursts / high or low windows. */
	__u32 memory_enabled;
};

/* UNCALIBRATED startup values. Experiments do not assume these are optimal. */
#define PHASE_DEFAULTS { .burst_ns = 3000000ULL, .window_ns = 20000000ULL, \
	.fault_threshold = 128, .boost_ns = 500000ULL, .confirm = 3, .memory_enabled = 1 }

struct phase_model {
	__u64 burst_start;
	__u64 window_start;
	__u64 minor_start;
	__u64 major_start;
	__u64 last_window_faults;
	__u64 last_window_cpu;
	__u32 burst_phase;
	__u32 short_streak;
	__u32 have_boundary;
	__u32 memory_active;
	__u32 high_streak;
	__u32 low_streak;
	__u32 window_seq;
};

struct phase_event {
	__u64 time_ns, runtime_ns, min_flt, maj_flt;
	__u64 window_faults, window_cpu_ns;
	__u32 tid, event, phase, burst_phase;
	__u32 short_streak, mem_high, mem_low, boosted, window_seq;
	__u64 granted_slice_ns; /* 0 unless this event records a slice grant. */
};

static inline void model_init(struct phase_model *m, __u64 runtime,
			      __u64 minor, __u64 major)
{
	*m = (struct phase_model){ .burst_start = runtime, .window_start = runtime,
		.minor_start = minor, .major_start = major };
}

static inline __u32 model_phase(const struct phase_model *m)
{
	return m->memory_active ? PH_MEMORY : m->burst_phase;
}

static inline __u64 model_slice_ns(const struct phase_model *m)
{
	return model_phase(m) == PH_MEMORY ? PH_MEMORY_SLICE_NS : PH_NORMAL_SLICE_NS;
}

/* One update for every observation. Only a genuine sleep completes a burst. */
static inline void model_update(struct phase_model *m, __u64 runtime,
                               __u64 minor, __u64 major,
                               const volatile struct phase_config *c,
                               int sleeping)
{
    __u64 burst = runtime >= m->burst_start ? runtime - m->burst_start : 0;
    __u64 cpu, faults;

    /* Burst classification: enter after N short bursts, leave on one long burst. */
    if (burst >= c->burst_ns) {
        m->burst_phase = PH_COMPUTE;
        m->short_streak = 0;
    }
    if (sleeping) {
        if (m->have_boundary && burst && burst < c->burst_ns) {
            if (m->short_streak < c->confirm)
                m->short_streak++;
            if (m->short_streak >= c->confirm)
                m->burst_phase = PH_INTERACTIVE;
        } else {
            m->short_streak = 0;
        }
        m->burst_start = runtime;
        m->have_boundary = 1;
    }

    /* Fault classification: N consecutive high/low CPU-time windows. */
    if (!c->memory_enabled) {
        m->memory_active = m->high_streak = m->low_streak = 0;
        return;
    }
    if (runtime < m->window_start || minor < m->minor_start || major < m->major_start) {
        m->memory_active = m->high_streak = m->low_streak = 0;
        goto next_window;
    }
    cpu = runtime - m->window_start;
    if (!cpu || cpu < c->window_ns)
        return;

    faults = minor - m->minor_start + major - m->major_start;
    m->last_window_faults = faults;
    m->last_window_cpu = cpu;
    m->window_seq++;
    /* Compare fault rates, not raw counts, in case the sample arrives late. */
    if (faults * c->window_ns >= c->fault_threshold * cpu) {
        m->low_streak = 0;
        if (m->high_streak < c->confirm)
            m->high_streak++;
        if (m->high_streak >= c->confirm)
            m->memory_active = 1;
    } else {
        m->high_streak = 0;
        if (m->low_streak < c->confirm)
            m->low_streak++;
        if (m->low_streak >= c->confirm)
            m->memory_active = 0;
    }
next_window:
    m->window_start = runtime;
    m->minor_start = minor;
    m->major_start = major;
}

static inline __u64 service_charge(__u64 delta, __u32 weight)
{
	return delta * 100 / (weight ? weight : 1);
}

#endif
