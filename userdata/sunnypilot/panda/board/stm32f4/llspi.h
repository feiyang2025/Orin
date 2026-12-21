#ifndef BOARD_STM32F4_LLSPI_H
#define BOARD_STM32F4_LLSPI_H

// The black panda (STM32F413) connects over USB. SPI comms is not wired on this
// board (board_black.has_spi == false), so spi_init()/gpio_spi_init() are never
// called at runtime. These stubs exist so the shared board/drivers/spi.h and the
// flasher path link; nothing materializes a transfer.
//
// If an F4 board with SPI comms is ever added, this needs the real F4
// implementation: SPI1 slave + DMA2 streams 2/3 plus a CS rising-edge EXTI
// handler that calls spi_cs_rising(), mirroring board/stm32h7/llspi.h.

void llspi_init(void) {
}

void llspi_queue(const uint8_t *tx, uint16_t tx_len) {
  (void)tx;
  (void)tx_len;
}

uint16_t llspi_rx_count(void) {
  return 0U;
}

#endif  // BOARD_STM32F4_LLSPI_H
