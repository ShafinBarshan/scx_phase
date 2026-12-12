/* SPDX-License-Identifier: GPL-2.0 */
#include <assert.h>
#include <stdio.h>
#include <linux/types.h>
#include "scx_phase.h"
#define MS 1000000ULL

int main(void)
{
	struct phase_config c = PHASE_DEFAULTS;
	struct phase_model m;
	__u64 runtime = 0;
	c.confirm = 2;
	model_init(&m, 0, 1000, 7);
	model_update(&m, MS, 1000, 7, &c, 1);
	assert(m.short_streak == 0 && model_phase(&m) == PH_UNKNOWN);
	model_update(&m, 2 * MS, 1000, 7, &c, 1);
	assert(m.short_streak == 1 && model_phase(&m) == PH_UNKNOWN);
	model_update(&m, 3 * MS, 1000, 7, &c, 1);
	assert(model_phase(&m) == PH_INTERACTIVE);
	model_update(&m, 4 * MS, 1000, 7, &c, 0);
	model_update(&m, 5 * MS, 1000, 7, &c, 0);
	assert(model_phase(&m) == PH_INTERACTIVE);
	model_update(&m, 6 * MS, 1000, 7, &c, 0);
	assert(model_phase(&m) == PH_COMPUTE); /* Exact threshold; no sleep needed. */
	model_update(&m, 6 * MS, 1000, 7, &c, 1);
	model_update(&m, 7 * MS, 1000, 7, &c, 1);
	model_update(&m, 8 * MS, 1000, 7, &c, 1);
	assert(model_phase(&m) == PH_INTERACTIVE);

	/* Counter levels at attachment are a baseline, not evidence. */
	model_init(&m, 100 * MS, 9000000, 800);
	model_update(&m, 120 * MS, 9000000, 800, &c, 0);
	assert(m.high_streak == 0 && !m.memory_active);

	/* Minor and major faults both count, without invented weighting. */
	model_init(&m, 0, 0, 0);
	model_update(&m, 20 * MS, 127, 1, &c, 0);
	assert(m.high_streak == 1 && !m.memory_active);
	model_update(&m, 40 * MS, 255, 1, &c, 0);
	assert(m.memory_active && model_phase(&m) == PH_MEMORY);
	assert(model_slice_ns(&m) == 40 * MS);
	model_update(&m, 60 * MS, 255, 1, &c, 0);
	assert(m.memory_active && m.low_streak == 1);
	model_update(&m, 80 * MS, 255, 1, &c, 0);
	assert(!m.memory_active && model_phase(&m) == PH_COMPUTE);
	assert(model_slice_ns(&m) == 20 * MS);

	/* Normalize late samples by actual CPU duration, not nominal duration. */
	model_init(&m, 0, 0, 0);
	model_update(&m, 40 * MS, 128, 0, &c, 0);
	assert(m.high_streak == 0);
	model_update(&m, 80 * MS, 384, 0, &c, 0);
	assert(m.high_streak == 1 && m.last_window_cpu == 40 * MS);
	assert(m.last_window_faults == 256 && m.window_seq == 2);

	/* Low evidence interrupts a high streak, and vice versa. */
	model_update(&m, 100 * MS, 384, 0, &c, 0);
	assert(m.high_streak == 0 && m.low_streak == 1);
	model_update(&m, 120 * MS, 512, 0, &c, 0);
	assert(m.high_streak == 1 && m.low_streak == 0 && !m.memory_active);

	/* Short blocked bursts still accumulate CPU fault windows across sleeps. */
	model_init(&m, 0, 0, 0);
	model_update(&m, 0, 0, 0, &c, 1);
	for (int i = 1; i <= 40; i++) {
		runtime = i * MS;
		model_update(&m, runtime, i * 10, 0, &c, 0);
		model_update(&m, runtime, i * 10, 0, &c, 1);
	}
	assert(m.burst_phase == PH_INTERACTIVE && model_phase(&m) == PH_MEMORY);
	c.memory_enabled = 0;
	model_update(&m, runtime, 400, 0, &c, 0);
	assert(model_phase(&m) == PH_INTERACTIVE);
	assert(model_slice_ns(&m) == 20 * MS);
	model_init(&m, 0, 0, 0);
	assert(model_slice_ns(&m) == 20 * MS);

	/* Actual-runtime accounting is based on actual runtime and weight. */
	assert(service_charge(40 * MS, 100) == 40 * MS);
	assert(service_charge(40 * MS, 200) == 20 * MS);
	assert(service_charge(4 * MS, 100) == 4 * MS);
	assert(service_charge(4 * MS, 200) == 2 * MS);
	assert(service_charge(4 * MS, 50) == 8 * MS);
	puts("PASS: burst boundaries, preemption, hysteresis, fault windows, normalization, precedence, recovery");
	return 0;
}
