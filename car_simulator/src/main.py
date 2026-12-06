from pathlib import Path

from common.src.logger import logger, setup_logger
from src.emulator import TelemetryEmulator


def main() -> None:
    setup_logger("car_simulator")

    data_dir = Path(__file__).resolve().parents[1] / "data" / "4"
    csv_path = data_dir / "test_log_4.csv"
    emulator = TelemetryEmulator(csv_path=str(csv_path))

    try:
        emulator.start_engine()
    except KeyboardInterrupt:
        logger.info("Stop emulatora")
        emulator.stop_engine()


if __name__ == "__main__":
    main()
