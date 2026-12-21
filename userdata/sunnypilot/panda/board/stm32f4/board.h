#include "board/boards/board_declarations.h"
#include "board/boards/unused_funcs.h"

#include "board/stm32f4/lladc.h"
#include "board/drivers/harness.h"
#include "board/drivers/fan.h"
#include "board/stm32f4/llfan.h"
#include "board/drivers/clock_source.h"
#include "board/boards/black.h"

uint16_t sound_output_level;

// The MPU safety framework (board/stm32h7/llmpu.h) is H7-only. On the F4 black
// board the opendbc safety copy stays plain, same as the test builds.
void mpu_safety_open(void) {}
void mpu_safety_close(void) {}
void mpu_init(void) {}
void mpu_check(void) {}

void sound_tick(void) {}

void detect_board_type(void) {
  current_board = &board_black;

  set_gpio_output(GPIOC, 14, 1);
  set_gpio_output(GPIOC, 5, 1);
  if(!detect_with_pull(GPIOB, 1, PULL_UP) && !detect_with_pull(GPIOB, 7, PULL_UP)){
    hw_type = HW_TYPE_UNKNOWN;
    print("F4 board detection: DOS (unsupported)\n");
  } else if((detect_with_pull(GPIOA, 4, PULL_DOWN)) || (detect_with_pull(GPIOA, 5, PULL_DOWN)) || (detect_with_pull(GPIOA, 6, PULL_DOWN)) || (detect_with_pull(GPIOA, 7, PULL_DOWN))){
    hw_type = HW_TYPE_UNKNOWN;
    print("F4 board detection: White Panda (unsupported)\n");
  } else if(detect_with_pull(GPIOA, 13, PULL_DOWN)) {
    hw_type = HW_TYPE_UNKNOWN;
    print("F4 board detection: Grey Panda (unsupported)\n");
  } else if(!detect_with_pull(GPIOB, 15, PULL_UP)) {
    hw_type = HW_TYPE_UNKNOWN;
    print("F4 board detection: Uno (unsupported)\n");
  } else {
    hw_type = HW_TYPE_BLACK_PANDA;
    print("F4 board detection: Black Panda\n");
  }
}
