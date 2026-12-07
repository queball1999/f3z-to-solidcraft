/// A conversion that cannot go on, with a message fit for the user.
#[derive(Debug, Clone, thiserror::Error)]
#[error("{0}")]
pub struct ConversionError(pub String);

impl ConversionError {
    /// A conversion error with this message.
    pub fn new(message: impl Into<String>) -> Self {
        ConversionError(message.into())
    }

    /// Whether this is the error a cancelled run stops with.
    pub fn is_cancel(&self) -> bool {
        self.0 == CANCELLED
    }
}

/// The message of the error a cancelled run stops with.
pub const CANCELLED: &str = "cancelled";

impl From<anyhow::Error> for ConversionError {
    fn from(e: anyhow::Error) -> Self {
        ConversionError(format!("{e:#}"))
    }
}

impl From<std::io::Error> for ConversionError {
    fn from(e: std::io::Error) -> Self {
        ConversionError(e.to_string())
    }
}
