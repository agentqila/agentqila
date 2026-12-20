//! Debug mode core: breakpoints on model requests, the pause / step / continue state machine and who may drive it.
//!
//! The step unit is one model request, held before it leaves for the provider. No I/O and no clock here: hosts (the
//! proxy, the Python and Node bindings) pass facts and time in and carry out what comes back. Conditions use the guard
//! rule engine's condition language (`cc-rules`); authorisation is `cc-catalog` privilege machinery.
#![deny(missing_docs)]

pub mod auth;
pub mod breakpoint;
pub mod debugger;
pub mod facts;
pub mod host;

pub use auth::{authorize, AuthDecision, AuthRequest, DebugAction};
pub use breakpoint::{parse, should_pause, BreakReason, Breakpoint, On, Scope};
pub use debugger::{
    Action, Admission, Authz, Config, DebugEvent, Debugger, HoldCtx, Poll, Release, ResolveError, Target, TimeoutAction,
};
pub use facts::{Mode, RequestFacts, SessionState, METRICS};
pub use host::JsonDebugger;
