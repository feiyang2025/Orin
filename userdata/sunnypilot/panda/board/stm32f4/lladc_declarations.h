#pragma once

// STM32F4/F413 sample-time selector table (the raw 3-bit SMPx field).
//
// This is a DIFFERENT table from the STM32H7 one, and swapping the two is how
// the SMPR1/SMPR2 channel mapping in adc_set_sample_time() got inverted in the
// first place -- the two families also disagree on which register covers which
// channels:
//
//   STM32F4 (stm32f413xx.h): ADC_SMPR1_SMP10 / ADC_SMPR2_SMP0
//            -> SMPR1 = channels 10..19, SMPR2 = channels  0..9
//   STM32H7 (stm32h735xx.h): ADC_SMPR2_SMP10
//            -> SMPR1 = channels  0..9,  SMPR2 = channels 10..19
//
// The values are raw 3-bit selectors, so only the names would be functionally
// wrong -- but the names are what led to the wrong mapping, so keep them right.
typedef enum {
  SAMPLETIME_3_CYCLES = 0,
  SAMPLETIME_15_CYCLES = 1,
  SAMPLETIME_28_CYCLES = 2,
  SAMPLETIME_56_CYCLES = 3,
  SAMPLETIME_84_CYCLES = 4,
  SAMPLETIME_112_CYCLES = 5,
  SAMPLETIME_144_CYCLES = 6,
  SAMPLETIME_480_CYCLES = 7
} adc_sample_time_t;

typedef enum {
  OVERSAMPLING_1 = 0,
  OVERSAMPLING_2 = 1,
  OVERSAMPLING_4 = 2,
  OVERSAMPLING_8 = 3,
  OVERSAMPLING_16 = 4,
  OVERSAMPLING_32 = 5,
  OVERSAMPLING_64 = 6,
  OVERSAMPLING_128 = 7,
  OVERSAMPLING_256 = 8,
  OVERSAMPLING_512 = 9,
  OVERSAMPLING_1024 = 10
} adc_oversampling_t;

typedef struct {
  ADC_TypeDef *adc;
  uint8_t channel;
  adc_sample_time_t sample_time;
  adc_oversampling_t oversampling;
} adc_signal_t;

// The only channels this board reads are the resistive supply divider (REVC,
// 1/11) and the two USB-C SBU lines -- all high impedance. Upstream used the
// longest sample time for exactly this reason ("The SBU lines are heavily loaded
// dividers, so they need the long sample to settle"); 480 ADC cycles is ~10 us.
// adc_get_raw() runs this with interrupts masked at ~10 Hz from the USB health
// path and 8 Hz from the tick handler, i.e. ~0.02% of wall time.
//
// oversampling is ignored on this part (there is no oversampler in F4); it is
// only carried because adc_signal_t is shared with the H7 build.
#define ADC_CHANNEL_DEFAULT(a, c) {.adc = (a), .channel = (c), .sample_time = SAMPLETIME_480_CYCLES, .oversampling = OVERSAMPLING_1}

// NOTE: the STM32F413 has no VREFINT calibration word at a documented address in this
// port, and 0x1FFF79E0 is the *provisioning chunk* on this part. The previous
// definition read that as if it were a calibration constant, which produced garbage
// voltages. The F4 runs from a fixed 3.3V rail, so the board's avdd_mV is authoritative.

void f4_adc_init(ADC_TypeDef *adc, uint32_t avdd_mV);
uint16_t adc_get_raw(const adc_signal_t *sig);
uint32_t adc_get_mV(const adc_signal_t *sig);
