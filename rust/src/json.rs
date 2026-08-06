//! Minimal JSON reader/writer (std only).
//!
//! Hook payloads are small and machine-generated, so a compact recursive-descent
//! parser is enough — and it keeps the binary dependency-free, which is the whole
//! point of the startup budget.

use std::collections::BTreeMap;
use std::fmt::Write as _;

#[derive(Debug, Clone, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(BTreeMap<String, Json>),
}

impl Json {
    pub fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(m) => m.get(key),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Json::Str(s) => Some(s),
            _ => None,
        }
    }

    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Json::Num(n) => Some(*n),
            _ => None,
        }
    }

    pub fn as_bool(&self) -> Option<bool> {
        match self {
            Json::Bool(b) => Some(*b),
            _ => None,
        }
    }

    pub fn as_obj(&self) -> Option<&BTreeMap<String, Json>> {
        match self {
            Json::Obj(m) => Some(m),
            _ => None,
        }
    }

    pub fn as_arr(&self) -> Option<&Vec<Json>> {
        match self {
            Json::Arr(a) => Some(a),
            _ => None,
        }
    }

    /// Convenience for the hook payloads: `data.str_at("tool_input", "command")`.
    pub fn str_at(&self, a: &str, b: &str) -> Option<&str> {
        self.get(a).and_then(|v| v.get(b)).and_then(|v| v.as_str())
    }

    pub fn obj(pairs: Vec<(&str, Json)>) -> Json {
        let mut m = BTreeMap::new();
        for (k, v) in pairs {
            m.insert(k.to_string(), v);
        }
        Json::Obj(m)
    }

    pub fn s(v: impl Into<String>) -> Json {
        Json::Str(v.into())
    }

    pub fn dump(&self) -> String {
        let mut out = String::new();
        self.write(&mut out);
        out
    }

    fn write(&self, out: &mut String) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(true) => out.push_str("true"),
            Json::Bool(false) => out.push_str("false"),
            Json::Num(n) => {
                if n.fract() == 0.0 && n.abs() < 1e15 {
                    let _ = write!(out, "{}", *n as i64);
                } else {
                    let _ = write!(out, "{}", n);
                }
            }
            Json::Str(s) => write_string(s, out),
            Json::Arr(items) => {
                out.push('[');
                for (i, v) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    v.write(out);
                }
                out.push(']');
            }
            Json::Obj(map) => {
                out.push('{');
                for (i, (k, v)) in map.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_string(k, out);
                    out.push(':');
                    v.write(out);
                }
                out.push('}');
            }
        }
    }
}

fn write_string(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

pub fn parse(text: &str) -> Option<Json> {
    let bytes: Vec<char> = text.chars().collect();
    let mut p = Parser { b: &bytes, i: 0 };
    p.ws();
    let v = p.value()?;
    Some(v)
}

struct Parser<'a> {
    b: &'a [char],
    i: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<char> {
        self.b.get(self.i).copied()
    }

    fn ws(&mut self) {
        while matches!(self.peek(), Some(' ') | Some('\t') | Some('\n') | Some('\r')) {
            self.i += 1;
        }
    }

    fn eat(&mut self, c: char) -> bool {
        if self.peek() == Some(c) {
            self.i += 1;
            true
        } else {
            false
        }
    }

    fn lit(&mut self, s: &str) -> bool {
        let chars: Vec<char> = s.chars().collect();
        if self.b.len() >= self.i + chars.len() && self.b[self.i..self.i + chars.len()] == chars[..]
        {
            self.i += chars.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self) -> Option<Json> {
        self.ws();
        match self.peek()? {
            '{' => self.object(),
            '[' => self.array(),
            '"' => self.string().map(Json::Str),
            't' => self.lit("true").then_some(Json::Bool(true)),
            'f' => self.lit("false").then_some(Json::Bool(false)),
            'n' => self.lit("null").then_some(Json::Null),
            _ => self.number(),
        }
    }

    fn object(&mut self) -> Option<Json> {
        if !self.eat('{') {
            return None;
        }
        let mut map = BTreeMap::new();
        self.ws();
        if self.eat('}') {
            return Some(Json::Obj(map));
        }
        loop {
            self.ws();
            let k = self.string()?;
            self.ws();
            if !self.eat(':') {
                return None;
            }
            let v = self.value()?;
            map.insert(k, v);
            self.ws();
            if self.eat(',') {
                continue;
            }
            if self.eat('}') {
                return Some(Json::Obj(map));
            }
            return None;
        }
    }

    fn array(&mut self) -> Option<Json> {
        if !self.eat('[') {
            return None;
        }
        let mut items = Vec::new();
        self.ws();
        if self.eat(']') {
            return Some(Json::Arr(items));
        }
        loop {
            let v = self.value()?;
            items.push(v);
            self.ws();
            if self.eat(',') {
                continue;
            }
            if self.eat(']') {
                return Some(Json::Arr(items));
            }
            return None;
        }
    }

    fn string(&mut self) -> Option<String> {
        if !self.eat('"') {
            return None;
        }
        let mut s = String::new();
        loop {
            let c = self.peek()?;
            self.i += 1;
            match c {
                '"' => return Some(s),
                '\\' => {
                    let e = self.peek()?;
                    self.i += 1;
                    match e {
                        'n' => s.push('\n'),
                        't' => s.push('\t'),
                        'r' => s.push('\r'),
                        'b' => s.push('\u{8}'),
                        'f' => s.push('\u{c}'),
                        '/' => s.push('/'),
                        '"' => s.push('"'),
                        '\\' => s.push('\\'),
                        'u' => {
                            let hex: String = self.b.get(self.i..self.i + 4)?.iter().collect();
                            self.i += 4;
                            let cp = u32::from_str_radix(&hex, 16).ok()?;
                            // surrogate pair
                            if (0xD800..0xDC00).contains(&cp) && self.peek() == Some('\\') {
                                let save = self.i;
                                self.i += 1;
                                if self.eat('u') {
                                    let hex2: String =
                                        self.b.get(self.i..self.i + 4)?.iter().collect();
                                    self.i += 4;
                                    let lo = u32::from_str_radix(&hex2, 16).ok()?;
                                    let combined =
                                        0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                                    s.push(char::from_u32(combined)?);
                                    continue;
                                }
                                self.i = save;
                            }
                            s.push(char::from_u32(cp).unwrap_or('\u{fffd}'));
                        }
                        other => s.push(other),
                    }
                }
                c => s.push(c),
            }
        }
    }

    fn number(&mut self) -> Option<Json> {
        let start = self.i;
        if self.peek() == Some('-') {
            self.i += 1;
        }
        while matches!(self.peek(), Some(c) if c.is_ascii_digit() || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-')
        {
            self.i += 1;
        }
        let s: String = self.b[start..self.i].iter().collect();
        s.parse::<f64>().ok().map(Json::Num)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_nested_hook_payload() {
        let v = parse(r#"{"tool_input":{"command":"ls -la"},"n":3,"ok":true}"#).unwrap();
        assert_eq!(v.str_at("tool_input", "command"), Some("ls -la"));
        assert_eq!(v.get("n").and_then(|x| x.as_f64()), Some(3.0));
        assert_eq!(v.get("ok").and_then(|x| x.as_bool()), Some(true));
    }

    #[test]
    fn roundtrips_escapes() {
        let v = parse(r#"{"s":"a\nb\t\"c\\dé"}"#).unwrap();
        assert_eq!(v.get("s").unwrap().as_str(), Some("a\nb\t\"c\\dé"));
        let again = parse(&v.dump()).unwrap();
        assert_eq!(again, v);
    }

    #[test]
    fn rejects_garbage() {
        assert!(parse("{not json").is_none());
    }

    #[test]
    fn dumps_ints_without_decimal_point() {
        let j = Json::obj(vec![("a", Json::Num(4.0))]);
        assert_eq!(j.dump(), r#"{"a":4}"#);
    }
}
