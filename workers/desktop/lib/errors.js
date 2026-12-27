// `code` is part of the protocol; omniqa_worker/desktop/handler.py maps it to a failure classification.
class DriverError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}
module.exports = { DriverError };
