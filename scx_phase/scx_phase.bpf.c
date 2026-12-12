/* SPDX-License-Identifier: GPL-2.0 */
/*
 * scx_phase: short/long CPU bursts, hysteresis, fault-window classification,
 * and a bounded phase-dependent virtual-time ordering preference.
 *
 * PH_MEMORY is a page-fault-based candidate, not a memory-bandwidth measurement.
 * PH_MEMORY gets a 40-ms quantum; all other phases get 20 ms. Only
 * PH_INTERACTIVE receives an ordering offset. Actual weighted service is charged
 * independently of quantum length.
 *
 * Derived from Linux v7.0 scx_simple:
 * Copyright (c) 2022 Meta Platforms, Inc. and affiliates.
 * Copyright (c) 2022 Tejun Heo <tj@kernel.org>
 * Copyright (c) 2022 David Vernet <dvernet@meta.com>
 */
#include <scx/common.bpf.h>
#include "scx_phase.h"

char _license[] SEC("license") = "GPL";
const volatile struct phase_config cfg = PHASE_DEFAULTS;
const volatile u32 trace_tid;
static u64 vtime_now;
UEI_DEFINE(uei);
#define SHARED_DSQ 0

struct task_ctx {
	struct phase_model model;
	u64 service_vtime;
	u64 accounted_runtime;
	u32 running;
};

struct {
	__uint(type, BPF_MAP_TYPE_TASK_STORAGE);
	__uint(map_flags, BPF_F_NO_PREALLOC);
	__type(key, int);
	__type(value, struct task_ctx);
} task_state SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__type(key, u32);
	__type(value, u64);
	__uint(max_entries, ST_COUNT);
} stats SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_RINGBUF);
	__uint(max_entries, 1 << 22);
} events SEC(".maps");

static __always_inline void count(u32 key)
{
	u64 *p = bpf_map_lookup_elem(&stats, &key);
	if (p)
		(*p)++;
}

static __always_inline struct task_ctx *lookup(struct task_struct *p)
{
	struct task_ctx *t = bpf_task_storage_get(&task_state, p, 0, 0);
	if (!t) {
		count(ST_MISSING);
		scx_bpf_error("missing task state tid=%d", p->pid);
	}
	return t;
}

static __always_inline void emit(struct task_struct *p, struct task_ctx *t,
				 u32 kind, u32 boosted, u64 granted_slice)
{
	struct phase_event *e;
	if (!trace_tid || trace_tid != p->pid)
		return;
	e = bpf_ringbuf_reserve(&events, sizeof(*e), 0);
	if (!e) {
		count(ST_DROPPED);
		return;
	}
	*e = (struct phase_event){
		.time_ns = bpf_ktime_get_ns(), .runtime_ns = p->se.sum_exec_runtime,
		.min_flt = p->min_flt, .maj_flt = p->maj_flt,
		.window_faults = t->model.last_window_faults,
		.window_cpu_ns = t->model.last_window_cpu,
		.tid = p->pid, .event = kind, .phase = model_phase(&t->model),
		.burst_phase = t->model.burst_phase,
		.short_streak = t->model.short_streak,
		.mem_high = t->model.high_streak, .mem_low = t->model.low_streak,
		.boosted = boosted,
		.window_seq = t->model.window_seq,
		.granted_slice_ns = granted_slice,
	};
	bpf_ringbuf_submit(e, 0);
	count(ST_EVENTS);
}

/* Use one slice policy for every route into execution. Keep the 20-ms
 * sleeper-credit clamp independent of the memory quantum. */
static __always_inline u64 grant_slice(struct task_ctx *t)
{
	u64 slice = model_slice_ns(&t->model);
	if (slice == PH_MEMORY_SLICE_NS)
		count(ST_MEMORY_SLICE);
	return slice;
}

/* One observation path for ticks, stopping and genuine sleeps. */
static __always_inline void observe(struct task_struct *p, u32 event)
{
    struct task_ctx *t = lookup(p);
    u64 runtime = p->se.sum_exec_runtime;
    u32 old;
    if (!t)
        return;
    old = model_phase(&t->model);
    /* Tick/stop charge execution; the sleep callback only classifies. */
    if (event != EV_SLEEP && t->running) {
        u64 delta = runtime >= t->accounted_runtime ? runtime - t->accounted_runtime : 0;
        t->service_vtime += service_charge(delta, p->scx.weight);
        t->accounted_runtime = runtime;
        if (time_before(vtime_now, t->service_vtime))
            vtime_now = t->service_vtime;
    }
    if (event == EV_STOP)
        t->running = 0;
    model_update(&t->model, runtime, p->min_flt, p->maj_flt, &cfg,
                 event == EV_SLEEP);
    if (old != model_phase(&t->model))
        count(ST_TRANSITIONS);
    emit(p, t, event, 0, 0);
}

s32 BPF_STRUCT_OPS_SLEEPABLE(phase_init_task, struct task_struct *p,
			    struct scx_init_task_args *args)
{
	return bpf_task_storage_get(&task_state, p, 0, BPF_LOCAL_STORAGE_GET_F_CREATE) ? 0 : -ENOMEM;
}

void BPF_STRUCT_OPS(phase_enable, struct task_struct *p)
{
	struct task_ctx *t = lookup(p);
	if (!t)
		return;
	__builtin_memset(t, 0, sizeof(*t));
	model_init(&t->model, p->se.sum_exec_runtime, p->min_flt, p->maj_flt);
	t->service_vtime = vtime_now;
	p->scx.dsq_vtime = vtime_now;
	emit(p, t, EV_ENABLE, 0, 0);
}

s32 BPF_STRUCT_OPS(phase_select_cpu, struct task_struct *p, s32 prev_cpu, u64 flags)
{
	bool idle = false;
	s32 cpu = scx_bpf_select_cpu_dfl(p, prev_cpu, flags, &idle);
	if (idle) {
		struct task_ctx *t = lookup(p);
		if (t) {
			u64 slice = grant_slice(t);
			count(ST_LOCAL);
			scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, slice, 0);
			emit(p, t, EV_LOCAL, 0, slice);
		}
	}
	return cpu;
}

void BPF_STRUCT_OPS(phase_enqueue, struct task_struct *p, u64 flags)
{
	struct task_ctx *t = lookup(p);
	u64 service, slice, bonus = 0;
	if (!t)
		return;
	count(ST_SHARED);
	service = t->service_vtime;
	if (time_before(service, vtime_now - PH_NORMAL_SLICE_NS))
		service = vtime_now - PH_NORMAL_SLICE_NS;
	t->service_vtime = service;
	if (model_phase(&t->model) == PH_INTERACTIVE) {
		bonus = cfg.boost_ns;
		if (bonus)
			count(ST_BOOST);
	}
	/*
	 * Offset applies on shared enqueues, including requeues. It is never
	 * subtracted from charged service, so repeated enqueues don't compound
	 * the credit. Current-burst detection removes stale preference on a
	 * subsequent enqueue, even if the task never sleeps again.
	 */
	slice = grant_slice(t);
	scx_bpf_dsq_insert_vtime(p, SHARED_DSQ, slice, service - bonus, flags);
	emit(p, t, EV_ENQUEUE, bonus != 0, slice);
}

void BPF_STRUCT_OPS(phase_dispatch, s32 cpu, struct task_struct *prev)
{
	if (!scx_bpf_dsq_move_to_local(SHARED_DSQ) && prev &&
	    (prev->scx.flags & SCX_TASK_QUEUED)) {
		struct task_ctx *t = lookup(prev);
		if (t) {
			u64 slice = grant_slice(t);
			prev->scx.slice = slice;
			emit(prev, t, EV_REFILL, 0, slice);
		}
	}
}

void BPF_STRUCT_OPS(phase_runnable, struct task_struct *p, u64 flags)
{
	struct task_ctx *t = lookup(p);
	if (t && (flags & SCX_ENQ_WAKEUP))
		emit(p, t, EV_WAKE, 0, 0);
}

void BPF_STRUCT_OPS(phase_running, struct task_struct *p)
{
	struct task_ctx *t = lookup(p);
	if (!t)
		return;
	t->accounted_runtime = p->se.sum_exec_runtime;
	t->running = 1;
	if (time_before(vtime_now, t->service_vtime))
		vtime_now = t->service_vtime;
	emit(p, t, EV_RUN, 0, 0);
}

void BPF_STRUCT_OPS(phase_tick, struct task_struct *p)
{
    observe(p, EV_TICK);
}

void BPF_STRUCT_OPS(phase_stopping, struct task_struct *p, bool runnable)
{
    observe(p, EV_STOP);
}

void BPF_STRUCT_OPS(phase_record_burst, struct task_struct *p, u64 flags)
{
    if (flags & SCX_DEQ_SLEEP)
        observe(p, EV_SLEEP);
}

s32 BPF_STRUCT_OPS_SLEEPABLE(phase_init)
{
	return scx_bpf_create_dsq(SHARED_DSQ, -1);
}

void BPF_STRUCT_OPS(phase_exit, struct scx_exit_info *ei) { UEI_RECORD(uei, ei); }

SCX_OPS_DEFINE(phase_ops,
	.init_task = (void *)phase_init_task, .enable = (void *)phase_enable,
	.select_cpu = (void *)phase_select_cpu, .enqueue = (void *)phase_enqueue,
	.dispatch = (void *)phase_dispatch, .runnable = (void *)phase_runnable,
	.running = (void *)phase_running, .tick = (void *)phase_tick,
	.stopping = (void *)phase_stopping, .quiescent = (void *)phase_record_burst,
	.init = (void *)phase_init, .exit = (void *)phase_exit, .name = "scx_phase");
