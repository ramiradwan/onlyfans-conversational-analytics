//! The app's record of its own failures: `diagnostics/failures.log` in the data folder and one
//! older file. This process is the only writer. An entry holds closed names and numbers only.
use crate::{policy, recovery::Report};
use std::{
    collections::VecDeque,
    fs,
    io::Write,
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const FOLDER: &str = "diagnostics";
const FILES: [&str; 2] = ["failures.1.log", "failures.log"];
const LIMIT: u64 = 64 * 1024;
const KEPT: Duration = Duration::from_secs(30 * 24 * 60 * 60);
/// How many entries the details on a page show.
const SHOWN: usize = 20;

pub struct Record {
    folder: PathBuf,
    version: String,
    /// Entries from before the data folder exists.
    unsaved: VecDeque<String>,
}

/// Where a page finds its failure in the record.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct Entry {
    pub time: String,
    #[serde(rename = "ref")]
    pub reference: String,
}

impl Record {
    /// Drops the entries that have become too old.
    pub fn open(data: &Path, version: &str, now: SystemTime) -> Self {
        let record = Self {
            folder: data.join(FOLDER),
            version: version.to_owned(),
            unsaved: VecDeque::new(),
        };
        let oldest = seconds(now).saturating_sub(KEPT.as_secs());
        for name in FILES {
            let text = record.read(name);
            let kept: Vec<&str> = text
                .lines()
                .filter(|line| parse(line).is_some_and(|time| time >= oldest))
                .collect();
            let mut next = kept.join("\n");
            if !kept.is_empty() {
                next.push('\n');
            }
            if next != text {
                let file = record.folder.join(name);
                let _ = if next.is_empty() {
                    fs::remove_file(file)
                } else {
                    fs::write(file, next)
                };
            }
        }
        record
    }

    /// A failure that the program has reported.
    pub fn reported(&mut self, now: SystemTime, report: &Report) -> Entry {
        self.add(
            now,
            format!(
                "{} {} {} {}:{} x{}",
                report.part, report.code, report.error, report.module, report.line, report.count
            ),
            report.reference.clone(),
        )
    }

    /// Something that the app itself has seen or done. `detail` is a closed word, like an exit code.
    pub fn seen(
        &mut self,
        now: SystemTime,
        code: &'static str,
        detail: &str,
        count: usize,
    ) -> Entry {
        let mut random = [0u8; 4];
        let _ = getrandom::fill(&mut random);
        let reference = random.iter().map(|byte| format!("{byte:02x}")).collect();
        self.add(now, format!("app {code} {detail} - x{count}"), reference)
    }

    pub fn version(&self) -> &str {
        &self.version
    }

    /// The last entries, the newest last. Deleting all saved data also deletes the files.
    pub fn last(&self) -> Vec<String> {
        let saved = FILES.map(|name| self.read(name));
        let unsaved = self.unsaved.iter().map(String::as_str);
        let mut entries: Vec<String> = (saved.iter().flat_map(|text| text.lines()))
            .filter(|line| parse(line).is_some())
            .chain(unsaved)
            .map(str::to_owned)
            .collect();
        entries.split_off(entries.len().saturating_sub(SHOWN))
    }

    fn add(&mut self, now: SystemTime, text: String, reference: String) -> Entry {
        let time = stamp(seconds(now));
        if self.unsaved.len() == SHOWN {
            self.unsaved.pop_front();
        }
        self.unsaved
            .push_back(format!("{time} {} {text} {reference}", self.version));
        if self.save().is_some() {
            self.unsaved.clear();
        }
        Entry { time, reference }
    }

    fn file(&self, name: &str) -> Option<PathBuf> {
        policy::safe_data_path(&self.folder.join(name)).ok()
    }

    fn read(&self, name: &str) -> String {
        self.file(name)
            .and_then(|file| fs::read_to_string(file).ok())
            .unwrap_or_default()
    }

    fn save(&self) -> Option<()> {
        // The program creates the data folder, and a first start looks at whether there is one.
        if !self.folder.parent()?.is_dir() {
            return None;
        }
        #[cfg(windows)]
        if !self.folder.is_dir() {
            crate::servicing_handoff::create_directory(&self.folder).ok()?;
        }
        let text: String = self
            .unsaved
            .iter()
            .map(|entry| format!("{entry}\n"))
            .collect();
        let [older, current] = [self.file(FILES[0])?, self.file(FILES[1])?];
        let size = fs::metadata(&current).map_or(0, |metadata| metadata.len());
        if size + text.len() as u64 > LIMIT {
            fs::rename(&current, older).ok()?;
        }
        fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(current)
            .and_then(|mut file| file.write_all(text.as_bytes()))
            .ok()
    }
}

fn seconds(time: SystemTime) -> u64 {
    time.duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

/// `2027-01-02T08:01:22Z`, by the days of the Gregorian calendar.
fn stamp(seconds: u64) -> String {
    let (days, rest) = (seconds / 86400, seconds % 86400);
    let shifted = days + 719_468;
    let era = shifted / 146_097;
    let day = shifted % 146_097;
    let year = (day - day / 1460 + day / 36_524 - day / 146_096) / 365;
    let day = day - (365 * year + year / 4 - year / 100);
    let month = (5 * day + 2) / 153;
    let (day, month) = (
        day - (153 * month + 2) / 5 + 1,
        if month < 10 { month + 3 } else { month - 9 },
    );
    let year = year + era * 400 + u64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rest / 3600,
        rest / 60 % 60,
        rest % 60
    )
}

/// The time of an entry, or nothing for a line that isn't one.
fn parse(line: &str) -> Option<u64> {
    let bytes = line.as_bytes();
    if line.len() > 400
        || !line.is_ascii()
        || line.split(' ').count() != 8
        || bytes.get(19) != Some(&b'Z')
    {
        return None;
    }
    let number = |from: usize, to: usize| line[from..to].parse::<u64>().ok();
    let (year, month, day) = (number(0, 4)?, number(5, 7)?, number(8, 10)?);
    let (year, month) = if month <= 2 {
        (year.checked_sub(1)?, month + 9)
    } else {
        (year, month - 3)
    };
    let days = (year * 365 + year / 4 - year / 100 + year / 400 + (153 * month + 2) / 5 + day)
        .checked_sub(719_469)?;
    let seconds = days * 86400 + number(11, 13)? * 3600 + number(14, 16)? * 60 + number(17, 19)?;
    (stamp(seconds) == line[..20]).then_some(seconds)
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Data(PathBuf);
    impl Data {
        fn new() -> Self {
            let mut nonce = [0u8; 8];
            getrandom::fill(&mut nonce).unwrap();
            let name: String = nonce.iter().map(|byte| format!("{byte:02x}")).collect();
            Self(std::env::temp_dir().join(format!("ofca-record-{name}")))
        }
        fn read(&self, name: &str) -> String {
            fs::read_to_string(self.0.join(FOLDER).join(name)).unwrap_or_default()
        }
    }
    impl Drop for Data {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn at(seconds: u64) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(seconds)
    }
    const NOW: u64 = 1_798_876_882;

    #[test]
    fn times_are_calendar_times() {
        for (seconds, text) in [
            (0, "1970-01-01T00:00:00Z"),
            (951_782_400, "2000-02-29T00:00:00Z"),
            (1_709_164_799, "2024-02-28T23:59:59Z"),
            (1_735_689_599, "2024-12-31T23:59:59Z"),
            (NOW, "2027-01-02T08:01:22Z"),
        ] {
            assert_eq!(stamp(seconds), text);
            assert_eq!(
                parse(&format!(
                    "{text} 1.0.13.0 app child_stopped - - x1 0a1b2c3d"
                )),
                Some(seconds)
            );
        }
        for line in [
            "",
            "2027-01-02",
            "2027-13-02T08:01:22Z 1 a b c d x1 e",
            "2027-01-02T08:01:22Z note",
        ] {
            assert_eq!(parse(line), None);
        }
    }

    #[test]
    fn an_entry_holds_time_version_part_code_class_place_count_and_reference() {
        let data = Data::new();
        fs::create_dir(&data.0).unwrap();
        let mut record = Record::open(&data.0, "1.0.13.0", at(NOW));
        let report: Report = serde_json::from_str(
            r#"{"schema":"ofca-failure/v1","part":"inbox","code":"inbox_damaged","error":"ProjectionDamaged",
                "module":"app.transport.manager","line":1158,"count":2,"ref":"4f2a9c01","ends":true,"needs":0}"#,
        )
        .unwrap();
        let entry = record.reported(at(NOW), &report);
        assert_eq!(
            (entry.time.as_str(), entry.reference.as_str()),
            ("2027-01-02T08:01:22Z", "4f2a9c01")
        );
        let own = record.seen(at(NOW + 1), "restarted", "-", 3);
        let text = data.read("failures.log");
        let expected = format!(
            "2027-01-02T08:01:22Z 1.0.13.0 inbox inbox_damaged ProjectionDamaged app.transport.manager:1158 x2 4f2a9c01\n\
             2027-01-02T08:01:23Z 1.0.13.0 app restarted - - x3 {}\n",
            own.reference
        );
        assert_eq!(text, expected);
        assert_eq!(record.last(), expected.lines().collect::<Vec<_>>());
        assert_eq!(
            Record::open(&data.0, "1.0.13.0", at(NOW)).last(),
            record.last(),
            "a new start reads it"
        );
        fs::remove_file(data.0.join(FOLDER).join(FILES[1])).unwrap();
        assert!(record.last().is_empty(), "the entries go with the file");
        record.seen(at(NOW + 2), "child_stopped", "-", 1);
        assert_eq!(record.last().len(), 1);
    }

    #[test]
    fn nothing_is_created_before_the_data_folder_exists() {
        let data = Data::new();
        let mut record = Record::open(&data.0, "1.0.13.0", at(NOW));
        record.seen(at(NOW), "port_conflict", "-", 1);
        assert!(!data.0.exists());
        assert_eq!(record.last().len(), 1);
        fs::create_dir(&data.0).unwrap();
        record.seen(at(NOW), "child_stopped", "-", 1);
        assert_eq!(data.read("failures.log").lines().count(), 2);
    }

    #[test]
    fn a_full_file_replaces_the_older_one() {
        let data = Data::new();
        fs::create_dir(&data.0).unwrap();
        let mut record = Record::open(&data.0, "1.0.13.0", at(NOW));
        for count in 0..3000 {
            record.seen(at(NOW), "child_stopped", "exit_1", count);
        }
        let mut names: Vec<_> = fs::read_dir(data.0.join(FOLDER))
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        assert_eq!(names, FILES);
        for name in FILES {
            assert!((1..=LIMIT as usize).contains(&data.read(name).len()));
        }
        assert!(data.read("failures.log").contains(" x2999 "));
        assert_eq!(record.last().len(), SHOWN);
    }

    #[test]
    fn a_start_drops_entries_older_than_thirty_days_and_lines_that_are_none() {
        let data = Data::new();
        fs::create_dir(&data.0).unwrap();
        let day = 24 * 60 * 60;
        let mut record = Record::open(&data.0, "1.0.13.0", at(NOW));
        record.seen(at(NOW), "child_stopped", "-", 1);
        fs::rename(
            data.0.join(FOLDER).join(FILES[1]),
            data.0.join(FOLDER).join(FILES[0]),
        )
        .unwrap();
        record.seen(at(NOW + day), "listener_lost", "-", 1);
        fs::OpenOptions::new()
            .append(true)
            .open(data.0.join(FOLDER).join(FILES[1]))
            .unwrap()
            .write_all(b"C:\\Users\\someone wrote this\n")
            .unwrap();
        let record = Record::open(&data.0, "1.0.13.0", at(NOW + 30 * day));
        assert_eq!(record.last().len(), 2);
        assert!(!data.read(FILES[1]).contains("someone"));
        let record = Record::open(&data.0, "1.0.13.0", at(NOW + 30 * day + 1));
        assert!(record
            .last()
            .iter()
            .all(|line| line.contains("listener_lost")));
        assert!(!data.0.join(FOLDER).join(FILES[0]).exists());
        assert!(Record::open(&data.0, "1.0.13.0", at(NOW + 32 * day))
            .last()
            .is_empty());
        assert_eq!(fs::read_dir(data.0.join(FOLDER)).unwrap().count(), 0);
    }
}
