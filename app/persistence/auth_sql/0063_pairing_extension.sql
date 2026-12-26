-- Bind a pairing to the extension whose origin offered it. Older rows stay empty.
ALTER TABLE companion_pairing_windows ADD COLUMN extension_id TEXT
    CHECK (extension_id IS NULL OR (length(extension_id) = 32 AND extension_id NOT GLOB '*[^a-p]*'));
ALTER TABLE agent_pairings ADD COLUMN extension_id TEXT
    CHECK (extension_id IS NULL OR (length(extension_id) = 32 AND extension_id NOT GLOB '*[^a-p]*'));

CREATE TRIGGER companion_pairing_windows_extension_guard
BEFORE UPDATE ON companion_pairing_windows
WHEN OLD.state != 'open' AND NEW.extension_id IS NOT OLD.extension_id
BEGIN SELECT RAISE(ABORT, 'companion pairing extension is immutable'); END;
CREATE TRIGGER agent_pairings_extension_guard BEFORE UPDATE OF extension_id ON agent_pairings
WHEN NEW.extension_id IS NOT OLD.extension_id
BEGIN SELECT RAISE(ABORT, 'companion pairing extension is immutable'); END;
