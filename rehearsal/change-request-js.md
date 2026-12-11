Also record who wrote each note: every note gets an `author` field set to the `email` from the token, and `remove`
only lets the author delete their own note (return `false` for someone else's). Add tests.
