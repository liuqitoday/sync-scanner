class ScannerError(Exception):
    def __init__(self, message, code=4):
        super().__init__(message)
        self.code = code


class ConfigError(ScannerError):
    def __init__(self, message):
        super().__init__(message, 2)


class LockBusy(ScannerError):
    def __init__(self, message="另一个进程正在使用此 manifest"):
        super().__init__(message, 3)
