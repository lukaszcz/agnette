;;; agl-indent.el --- Indentation engine for agl-mode -*- lexical-binding: t; -*-

;; Package-Requires: ((emacs "27.1"))

;;; Commentary:

;; A hand-written indentation engine for AgL, in the python-mode family.
;;
;; AgL uses significant indentation, so no single "correct" column exists
;; after a block ends: the engine computes one target and TAB then cycles
;; through the enclosing levels.  The rules it implements come from the
;; layout section of docs/agl/reference/lexical-structure.md:
;;
;; - Bracket continuation: while a `(', `[', `{', `%{' or `%!{' interpolation is
;;   open, the logical line continues, and a continuation line aligns with
;;   the bracket's content column — except the line that closes the
;;   bracket, which returns to the level of the line that opened it.
;; - Enum member fields: a member's fields hang one level under the member
;;   itself, which starts after its `|', whether they are an indented block
;;   or a parenthesized payload opened at the end of the member's line.
;; - Branch-marker continuation: a line whose first token is `|', `else',
;;   `catch', `finally', `until', or `done' continues the enclosing
;;   construct and aligns with the line that opened it, or with the `|'
;;   sibling that already stands at the branch column.
;; - Operator continuation: a line ending with an operator that awaits its
;;   operand is unfinished, so the next line is computed one level under the
;;   statement and left as written when deeper.  A line indented under its
;;   statement and opening with an operator continues it as well and is left
;;   as written; at the block's own level it is an item of its own, so the
;;   computed target carries over and TAB offers the continuation column.
;;   A statement written over several lines is measured from its first line,
;;   and its header is read across all of them.
;; - Symbolic continuation: a line whose first token is `->', `=>', or `='
;;   wraps the line above it — a signature's return type, a body's or a
;;   binder's `=', a branch's arrow — and indents one level under the line
;;   it continues, or alongside it when that line is itself such a wrap.
;; - Module-level declarations: the grammar admits a `def', `record',
;;   `enum', `exception', `type', `import', `export', or `scope' only at a
;;   module's root and inside a scope region, never inside a block body, so
;;   such a line returns to the level of the region enclosing it rather
;;   than carrying the body above it over.
;; - Block opening: a line that opens a suite indents its body one
;;   `agl-indent-offset' deeper.  A declaration that carries no body — an
;;   `extern def', a `builtin def', a bare modifier line, a record or enum
;;   whose fields are written inline — opens nothing.
;; - Otherwise the previous logical line's indentation carries over, taken
;;   from where that logical line began rather than from its last physical
;;   line.
;;
;; A line is placed again as soon as typing settles which construct it is:
;; on the `|', `@', or closing bracket that can only start one thing, on the
;; whitespace that tells a declaration keyword from a name beginning with
;; the same letters, on the last letter of a branch marker, and — for a
;; line holding nothing but `builtin', `extern', or `program', which no
;; separator ever follows — on the newline that ends it.
;;
;; `$' verbatim block payloads and multi-line templates are verbatim text,
;; so a line inside one is never re-indented, and backward scans treat
;; those regions as opaque.  Both checks read `syntax-ppss' rather than
;; the buffer text, since the propertize layer is what marks those regions.

;;; Code:

;; `agl-mode.el' requires this file after defining the mode, so requiring it
;; back would be circular; the few helpers used from it are declared instead.
(declare-function agl--ident-boundary-after-p "agl-mode" (pos))
(declare-function agl--ident-boundary-before-p "agl-mode" (pos))
(declare-function agl--operator-name-char-p "agl-mode" (char))
(declare-function agl--standalone-token-start-p "agl-mode" (pos))
(defvar agl--ident-stop-char-list)

(defcustom agl-indent-offset 2
  "Number of columns AgL indents a nested block, matching stdlib style."
  :type 'integer
  :safe #'integerp
  :group 'agl)

;; ---------------------------------------------------------------------------
;; Structural scan cache
;; ---------------------------------------------------------------------------

(defvar agl--scan-cache nil
  "Hash table memoizing structural scans, or nil when nothing is memoized.

Bound by `agl-indent-region'.  It maps a line\='s start to an alist of
\(KIND . VALUE), where VALUE depends only on that line and the lines above
it.  Lines are placed top to bottom and only the line being placed changes,
after all scans made for it, so every entry made earlier in the call still
holds and a block is scanned once rather than once per line below it.

The invariant relied on: a scan whose value depends on a line\='s own
indentation (`agl--parent-line\=', `agl--pipe-owner\=') is made only for lines
above the line being placed, never for that line itself, whose
indentation is about to change.")

(defun agl--cache-get (kind pos)
  "Return (KIND . VALUE) memoized for the line starting at POS, or nil."
  (and agl--scan-cache
       (assq kind (gethash pos agl--scan-cache))))

(defun agl--cache-put (kind pos value)
  "Memoize VALUE as the KIND scan of the line starting at POS."
  (when agl--scan-cache
    (puthash pos (cons (cons kind value) (gethash pos agl--scan-cache))
             agl--scan-cache)))

(defun agl--memoized (kind compute)
  "Return the KIND scan of the current line, calling COMPUTE unless memoized.

COMPUTE runs with point at the line\='s start and may move it."
  (let* ((bol (line-beginning-position))
         (hit (agl--cache-get kind bol)))
    (if hit
        (cdr hit)
      (let ((value (save-excursion (goto-char bol) (funcall compute))))
        (agl--cache-put kind bol value)
        value))))

;; ---------------------------------------------------------------------------
;; Line predicates
;; ---------------------------------------------------------------------------

(defconst agl--branch-marker-re
  (concat "\\(?:|\\|" (regexp-opt '("else" "catch" "finally" "until" "done")) "\\)")
  "Regexp matching a branch marker that continues the enclosing construct.

The markers are `|', `else', `catch', `finally', `until', and `done'
(see the layout rules in docs/agl/reference/lexical-structure.md).  A scope
region's `end' also closes what a header opened, but it names the region
it closes rather than continuing the nearest construct, so it is placed
by `agl--scope-closer-indent' instead.")

(defconst agl--marker-or-closer-re
  (concat "\\(?:" agl--branch-marker-re "\\|end\\)")
  "Regexp matching a branch marker or a scope region's closer.

Both change which construct the line being typed belongs to, so both are
worth re-indenting on as soon as the word is complete.")

(defconst agl--continuation-symbol-re
  "\\(?:=>\\|->\\|=\\)"
  "Regexp matching a symbolic token that can only continue the line above.

No AgL construct begins with `->', `=>', or `=', so a line opening with
one wraps the line before it (see the layout rules in
docs/agl/reference/lexical-structure.md).  The two-character spellings
lead the alternation so a maximal match wins.")

(defconst agl--word-operator-re
  (concat "\\(" (regexp-opt '("and" "or" "is" "in" "to" "downto" "step" "with" "as" "as?"))
          "\\)")
  "Regexp matching a word operator that takes a left operand.")

(defconst agl--module-header-re
  "\\(?:infix[lr]\\|\\(?:import\\|use\\|export\\)\\)[ \t]+"
  "Regexp matching the word opening a module header, and the space after it.")

(defconst agl--block-opener-symbol-re
  "\\(?:=>\\|->\\|[=:]\\)[ \t]*$"
  "Regexp matching a symbolic suite introducer ending a line's code.

A line ending in `=', `:', `=>', or `->' has its body on the following
lines.  The spelling alone does not settle it: `a->' is a single AgL
identifier and the `=' of `>=' belongs to that comparison operator, so
`agl--block-opener-symbol-p' accepts a match only where it is a whole
operator token.")

(defconst agl--block-opener-keyword-re
  (concat (regexp-opt '("of" "do" "try" "else" "then" "if")) "[ \t]*$")
  "Regexp matching a keyword suite introducer ending a line's code.

As with `agl--block-opener-symbol-re' the spelling must be a whole token:
`registry', `undo', and `motif' end in these letters without being them,
which is what `agl--block-opener-keyword-p' checks.")

(defconst agl--verbatim-block-opener-re "\\$[ \t]*$"
  "Regexp matching a `$' verbatim literal opener that carries no inline payload.

`$' is escaped since it would otherwise be read as the regexp
end-of-line anchor.")

(defconst agl--declaration-keyword-re
  (regexp-opt '("def" "record" "enum" "exception" "type" "trait" "instance"
                "extern" "builtin" "program" "import" "use" "export" "scope"
                "infixl" "infixr"))
  "Regexp matching a keyword that declares a module item.

The grammar admits these declarations at a module's root and inside a
scope region only, never inside a block body (see the item list in
docs/agl/reference/grammar.md), so such a line returns to the level of
the region enclosing it instead of continuing the body above.  `let' and
`var' are absent: they declare bindings, which a block does admit.")

(defconst agl--non-operand-words
  '("def" "record" "enum" "type" "trait" "instance" "program" "exception"
    "extern" "builtin" "infixl" "infixr" "let" "var")
  "Words that open no operand, so a line starting with one completes none.")

(defconst agl--declaration-head-re
  "[^][ \t(){},|;=]+"
  "Regexp matching the name a declaration declares.

An AgL name consumes everything that is not whitespace and not a
structural delimiter, and `::' makes a qualified head one token
(`enum Workflow::Status'), so the class subtracts the delimiters rather
than listing what a name admits.")

(defconst agl--modifier-only-re
  (concat "\\`[ \t]*" (regexp-opt '("builtin" "extern" "program")) "[ \t]*\\'")
  "Regexp matching a line carrying nothing but a declaration modifier.

`builtin', `extern', and `program' each prefix a declaration the grammar
lets start on the line below, which is then that modifier's sibling
rather than its body.")

(defconst agl--body-less-declaration-re
  (concat "\\`[ \t]*" (regexp-opt '("builtin" "extern")) "[ \t]+def[ \t]")
  "Regexp matching a declaration that never carries a body.

A `builtin def' is implemented by the host and an `extern def' by its
Python companion, so no block follows either.")

(defconst agl--marker-builtin-trait-re
  (concat "\\`[ \t]*builtin[ \t\n]+trait[ \t\n]+"
          (regexp-opt '("Eq" "Hashable" "Decodable")) "[ \t\n]*\\[")
  "Regexp matching builtin traits with no members.")

(defconst agl--type-declaration-re
  (concat "\\`[ \t]*\\(?:builtin[ \t]+\\)?"
          (regexp-opt '("record" "enum" "exception")) "[ \t]")
  "Regexp matching a record, enum, or exception declaration line.")

(defconst agl--enum-declaration-re
  "\\`[ \t]*\\(?:builtin[ \t]+\\)?enum[ \t]"
  "Regexp matching an enum declaration line.")

(defconst agl--inline-bare-member-re
  (concat agl--enum-declaration-re ".*|[ \t]*" agl--declaration-head-re "[ \t]*\\'")
  "Regexp matching an enum header whose last inline member is a bare name.

Such a member may take its fields in the block below.")

(defconst agl--bare-member-re
  (concat "\\`" agl--declaration-head-re "[ \t]*\\'")
  "Regexp matching the text of an enum member declared by a bare name.

A qualified spelling also matches, since `::' is part of a declaration
head; `agl--field-block-column' tells the two apart.")

(defconst agl--type-header-re
  (concat "\\`[ \t]*\\(?:builtin[ \t]+\\)?"
          (regexp-opt '("record" "enum" "exception"))
          "[ \t]+" agl--declaration-head-re
          "\\(?:[ \t]*\\[[^]]*\\]\\)?"
          "\\(?:[ \t]+extends[ \t]+" agl--declaration-head-re "\\)?"
          "[ \t]*=?[ \t]*\\'")
  "Regexp matching a record, enum, or exception whose body is a block.

These three declarations may write their members inline instead —
`record P(x: int)', `enum Flag | On | Off' — and then own no block at
all, so a header opens one only when nothing but the declared name, its
type parameters, an `extends' base, and the optional `=' is on the
line.")

(defconst agl--block-header-re
  (concat "\\`[ \t]*\\(?:"
          (regexp-opt '("record" "enum" "exception" "trait" "instance" "scope" "program"
                        "def" "extern" "builtin" "for" "while" "do" "if" "case" "try"))
          "\\)")
  "Regexp matching a line that starts a declaration or compound statement.

Anchored at the line start: one of these keywords further along the line
is an argument or string content (`print(\"do it\")'), not a header.")

(defun agl--line-empty-p ()
  "Return non-nil when the current line has only whitespace on it."
  (save-excursion
    (beginning-of-line)
    (looking-at-p "[ \t]*$")))

(defun agl--line-comment-p ()
  "Return non-nil if the current line's first token is a comment."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (and (not (eolp))
         (eq (char-after) ?#)
         (save-excursion (nth 4 (syntax-ppss (1+ (point))))))))

(defun agl--line-skippable-p ()
  "Return non-nil if the current line is ignored for layout purposes.

Blank lines and comment-only lines do not participate in layout."
  (or (agl--line-empty-p) (agl--line-comment-p)))

(defun agl--line-code-end ()
  "Return the position where the current line's code ends.

A trailing comment is not code, so it is excluded; the result is the
end of line when the line carries no comment."
  (save-excursion
    (beginning-of-line)
    (let ((limit (line-end-position))
          (found nil))
      (while (and (not found) (< (point) limit))
        (if (and (eq (char-after) ?#)
                 ;; `syntax-ppss' leaves point at its argument, so the scan
                 ;; is wrapped: without it the recorded position lands after
                 ;; the `#' and the comment stays in the code text.
                 (save-excursion (nth 4 (syntax-ppss (1+ (point))))))
            (setq found (point))
          (forward-char 1)))
      (or found limit))))

(defun agl--goto-code-start ()
  "Move to the current line\='s first token past its attributes.

An attribute whose arguments span lines ends on a later one, where point is
then left."
  (beginning-of-line)
  (skip-chars-forward " \t")
  (agl--skip-attributes (point-max) " \t"))

(defun agl--line-code ()
  "Return the current line\='s code past its attributes."
  (save-excursion
    (agl--goto-code-start)
    (buffer-substring-no-properties (point) (agl--line-code-end))))

(defun agl--opaque-line-p ()
  "Return non-nil if the current line lies inside a verbatim region.

A `$' verbatim block payload and a multi-line template are significant
text, so a line whose start is already inside one is never re-indented."
  ;; `syntax-ppss' leaves point at its argument, so the scan is wrapped:
  ;; a predicate that silently moved point would corrupt every caller.
  (save-excursion
    (let* ((bol (line-beginning-position))
           (probe (min (point-max) (1+ bol))))
      (and (or (nth 3 (syntax-ppss bol))
               (nth 3 (syntax-ppss probe)))
           t))))

(defvar agl--crossed-verbatim-region nil
  "Set by `agl--goto-previous-code-line' when it skipped a verbatim region.

A `$' verbatim block payload IS its opener's block, so a line following
the payload returns to the opener's own level instead of indenting under it.")

(defun agl--scan-previous-code-line ()
  "Scan back from the current line for the previous line taking part in layout.

Return (FOUND POINT CROSSED): whether one was found, where point ended,
and whether a verbatim region was skipped.  A skippable line already
scanned from is jumped over by its memoized answer."
  (let ((found nil)
        (more t)
        (crossed nil))
    (while (and more (not found) (zerop (forward-line -1)))
      (cond
       ((agl--line-skippable-p)
        (let ((memo (cdr (agl--cache-get 'previous (point)))))
          (when memo
            (goto-char (nth 1 memo))
            (setq found (car memo)
                  more nil
                  crossed (or crossed (nth 2 memo))))))
       ((agl--opaque-line-p)
        ;; Move to where the region began and keep scanning: its interior is
        ;; verbatim text, and the opener's own line is the code line wanted.
        ;; Stop here only when that line carries code before the region.
        (let* ((bol (line-beginning-position))
               (start (or (nth 8 (syntax-ppss (min (point-max) (1+ bol))))
                          (nth 8 (syntax-ppss bol)))))
          (when start
            (goto-char start)
            (setq crossed t)
            (setq found (save-excursion
                          (skip-chars-backward " \t")
                          (not (bolp))))
            (beginning-of-line))))
       (t (setq found t))))
    (list found (point) crossed)))

(defun agl--goto-previous-code-line ()
  "Move to the previous line that participates in layout.

Skips blank and comment-only lines, and skips over verbatim regions so a
`$' verbatim payload or template body never acts as the previous line.
Return non-nil when such a line was found."
  (let ((memo (agl--memoized 'previous #'agl--scan-previous-code-line)))
    (goto-char (nth 1 memo))
    (setq agl--crossed-verbatim-region (nth 2 memo))
    (car memo)))

(defun agl--parent-line ()
  "Return the start of the code line enclosing the current one, or nil.

That is the nearest code line above indented less than this one; a line at
column 0 has none.  While `agl--scan-cache\=' is bound, the walk jumps over
the lines nested in each line it meets through that line\='s own memoized
parent, so scanning a long block costs its depth, not its length.  Without
the cache it visits every line up to the parent."
  (agl--memoized
   'parent
   (lambda ()
     (let* ((indent (current-indentation))
            (parent nil)
            ;; Nothing is indented less than column 0: skip the walk.
            (more (and (> indent 0) (agl--goto-previous-code-line))))
       (while (and more (null parent))
         (if (< (current-indentation) indent)
             (setq parent (point))
           (let ((hit (agl--cache-get 'parent (point))))
             (cond ((null hit) (setq more (agl--goto-previous-code-line)))
                   ((cdr hit) (goto-char (cdr hit)))
                   (t (setq more nil))))))
       parent))))

(defun agl--enclosing-lines ()
  "Return the starts of the code lines enclosing the current line, innermost first.

These are the previous code line and then its chain of parents: each is
indented strictly less than the one before it."
  (save-excursion
    (beginning-of-line)
    (let ((lines nil)
          (line (and (agl--goto-previous-code-line) (point))))
      (while line
        (push line lines)
        (goto-char line)
        (setq line (agl--parent-line)))
      (nreverse lines))))

;; ---------------------------------------------------------------------------
;; Indentation computation
;; ---------------------------------------------------------------------------

(defun agl--closing-bracket-line-p ()
  "Return non-nil if the current line opens with a closing bracket."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (and (memq (char-after) '(?\) ?\] ?\})) t)))

(defun agl--enclosing-bracket-column ()
  "Return the content column of the innermost open bracket, or nil.

While a bracket is open the logical line continues, so a continuation
line aligns just past that bracket.  A bracket that ends its line has no
content column to offer, so its lines indent one level under the item
it belongs to: the enum member when the line declares one, and the line
itself otherwise.  A line that opens with the closing bracket ends that
logical line instead of continuing it, so it returns to the level of the
line the bracket was opened on."
  (let* ((state (save-excursion (syntax-ppss (line-beginning-position))))
         (open (nth 1 state)))
    (when open
      (save-excursion
        (cond
         ((agl--closing-bracket-line-p)
          (goto-char open)
          (current-indentation))
         (t
          (goto-char open)
          (forward-char 1)
          (skip-chars-forward " \t")
          (if (eolp)
              (+ (progn (goto-char open)
                        (or (agl--enum-member-column) (current-indentation)))
                 agl-indent-offset)
            (current-column))))))))

(defun agl--leading-operator-line-p ()
  "Return non-nil if the current line opens with an operator.

A `.\=', a word operator, or an operator name, however it is spaced.  The
symbolic continuations `=\=', `->\=' and `=>\=' are not counted."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (cond
     ((memq (char-after) '(?. nil)) (not (eolp)))
     ((looking-at ":="))
     ((looking-at agl--word-operator-re)
      (agl--ident-boundary-after-p (match-end 1)))
     (t
      (let ((start (point)))
        (while (agl--operator-name-char-p (char-after))
          (forward-char 1))
        (and (> (point) start)
             (not (member (buffer-substring-no-properties start (point))
                          '("$" "|" "=" "->" "=>")))))))))

(defun agl--line-dangles-p ()
  "Return non-nil if the current line ends with an operator awaiting its operand.

`=\=' and `=>\=' open a suite instead.  A word operator is one only after an
operand, and a symbol only when spaced from what precedes it, since an
operator character may end a name."
  (save-excursion
    (let ((bol (line-beginning-position))
          (end (agl--line-code-end))
          start token before)
      (goto-char end)
      (skip-chars-backward " \t" bol)
      (setq end (point))
      (skip-chars-backward "^ \t()[]{},\"'" bol)
      (setq start (point)
            token (buffer-substring-no-properties start end))
      (skip-chars-backward " \t" bol)
      (setq before (char-before))
      (and
       (< start end)
       (not (nth 3 (save-excursion (syntax-ppss start))))
       (cond
        ((string-match-p (concat "\\`" agl--word-operator-re "\\'") token)
         (and (> (point) bol)
              (not (memq before '(?\( ?\[ ?\{ ?,)))
              (not (agl--operator-name-char-p before))
              (not (looking-back "\\_<print[ \t]+not" bol))
              (not (save-restriction
                     (narrow-to-region bol (point))
                     (agl--line-dangles-p)))))
        ;; The prefix `not\=' is a name after an operand or another `not\='.
        ((string= token "not")
         (and (not (and (looking-back "\\_<not\\_>" bol)
                        (save-restriction
                          (widen)
                          (save-excursion
                            (goto-char (agl--line-code-end))
                            (skip-chars-backward " \t" bol)
                            (= (point) end)))))
              (or (= (point) bol)
                  (agl--operator-name-char-p before)
                  (memq before '(?\( ?\[ ?\{ ?,))
                  (save-restriction
                    (narrow-to-region bol (point))
                    (agl--line-dangles-p)))))
        ((string-suffix-p "." token) (> (length token) 1))
        (t
         (and (not (member token '("$" "|" "=" "=>" ":=")))
              (seq-every-p (lambda (char)
                             (or (agl--operator-name-char-p char) (eq char ?:)))
                           token)
              (not (string-suffix-p "::" token))
              ;; Only a negating `-' needs no operand before it: after
              ;; another operator or an open bracket, a symbol is a value.
              (or (string= token "-")
                  (not (or (memq before '(?\( ?\[ ?\{ ?,))
                           (and before (agl--ends-in-operator-p (point) bol))))))))))))

(defun agl--ends-in-operator-p (end bol)
  "Return non-nil if the token ending at END, on the line at BOL, is an operator.

That is a run of operator characters and `=' standing on its own."
  (save-excursion
    (goto-char end)
    (skip-chars-backward "^ \t()[]{},\"'" bol)
    (and (< (point) end)
         (seq-every-p (lambda (char) (or (agl--operator-name-char-p char) (eq char ?=)))
                      (buffer-substring-no-properties (point) end)))))

(defun agl--code-above-dangles-p ()
  "Return non-nil if the code just above the current line awaits an operand.

The line read is the nearest above with anything on it, which may close a
multi-line literal."
  (agl--memoized
   'code-above-dangles
   (lambda ()
     (let (found links answer hit)
       (while (and (not found) (not hit) (zerop (forward-line -1)))
         (if (agl--line-skippable-p)
             (progn
               (setq hit (agl--cache-get 'code-above-dangles (point)))
               (unless hit (push (point) links)))
           (setq found t)))
       (setq answer (if hit (cdr hit) (and found (agl--line-dangles-p))))
       (dolist (line links) (agl--cache-put 'code-above-dangles line answer))
       answer))))

(defun agl--module-header-line-p ()
  "Return non-nil if the current line opens a module header.

`infixl\=' and `infixr\=' name an operator.  `import\=', `use\=' and
`export\=' spell a path, and are ordinary names before anything else;
`export\=' also prefixes a declaration, which is no header."
  (save-excursion
    (agl--goto-code-start)
    (when (looking-at agl--module-header-re)
      (or (agl--first-word-p "infixl")
          (agl--first-word-p "infixr")
          (progn (goto-char (match-end 0))
                 (and (looking-at-p "[[:alpha:]_]")
                      (not (looking-at-p agl--declaration-keyword-re))
                      (not (looking-at-p agl--word-operator-re))))))))

(defun agl--supplies-operand-p (start)
  "Return non-nil if this line is the operand owed to the statement at START.

The code above awaits one, that statement is no module header, and the line
opens neither a declaration, a binding nor an attribute."
  (and (agl--code-above-dangles-p)
       (not (agl--attribute-line-p))
       (not (member (agl--line-first-word) agl--non-operand-words))
       (not (save-excursion
              (goto-char start)
              (agl--module-header-line-p)))))

(defun agl--dangling-above-p ()
  "Return non-nil if this line is the operand owed to the statement above."
  (save-excursion
    (beginning-of-line)
    (let ((start (and (agl--code-above-dangles-p)
                      (save-excursion
                        (and (agl--goto-previous-code-line)
                             (agl--logical-line-start))))))
      (and start (agl--supplies-operand-p start)))))

(defun agl--logical-line-start ()
  "Return the start of the statement the current line belongs to.

A line continues the one above inside brackets, after an operator awaiting
its operand, when it opens with `=\=', `->\=' or `=>\=', and when it opens with
another operator and is indented under a statement that opens no block."
  (let ((agl--crossed-verbatim-region nil)
        (links nil)
        (start nil))
    (save-excursion
      (beginning-of-line)
      (while (not start)
        (let* ((line (point))
               (hit (agl--cache-get 'statement line))
               (open (and (not hit) (car (nth 9 (syntax-ppss line))))))
          (cond
           (hit (setq start (cdr hit)))
           (open (goto-char open)
                 (beginning-of-line)
                 (push (list line 'joined) links))
           (t (goto-char line)
              (let ((kind (cond ((agl--continuation-symbol-line-p) 'joined)
                                ((or (agl--code-above-dangles-p)
                                     (agl--leading-operator-line-p))
                                 'operator))))
                (if (and kind (agl--goto-previous-code-line))
                    (push (list line kind (point) agl--crossed-verbatim-region) links)
                  (setq start line)
                  (agl--cache-put 'statement line start)))))))
      ;; Oldest first: each line joins the statement above or starts its own.
      (dolist (link links)
        (let ((line (nth 0 link)))
          (unless (or (eq (nth 1 link) 'joined)
                      (progn (goto-char line) (agl--supplies-operand-p start))
                      (and (agl--leading-operator-line-p)
                           (> (current-indentation)
                              (progn (goto-char start) (current-indentation)))
                           (or (nth 3 link)
                               (progn (goto-char (nth 2 link))
                                      (not (agl--opens-suite-p start))))))
            ;; A leading operator at block level starts an item of its own.
            (setq start line))
          (agl--cache-put 'statement line start))))
    start))

(defun agl--logical-line-indentation ()
  "Return the indentation of the line the current line\='s item began on."
  (save-excursion
    (goto-char (agl--logical-line-start))
    (current-indentation)))

(defun agl--branch-marker-line-p ()
  "Return non-nil if the current line begins with a branch marker."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (and (looking-at agl--branch-marker-re)
         (if (eq (char-after) ?|)
             ;; A branch `|' stands alone.  Operator characters after it
             ;; make one `OP_NAME' instead — `|>' is a user infix operator,
             ;; so such a line continues an expression rather than opening
             ;; a branch.
             (let ((next (char-after (1+ (point)))))
               (or (null next) (memq next '(?\s ?\t ?\n))))
           ;; A word marker must not be the prefix of a longer AgL
           ;; identifier (`done-with' is one name).
           (agl--ident-boundary-after-p (match-end 0))))))

(defun agl--continuation-symbol-line-p ()
  "Return non-nil if the current line begins with a symbolic continuation.

The spelling alone does not settle it: an operator name is a maximal run
of operator characters, so the `==' opening a line is one comparison
token rather than the `=' marker, and `->>' is one user operator rather
than `->'."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (and (looking-at agl--continuation-symbol-re)
         (not (agl--operator-name-char-p (char-after (match-end 0)))))))

(defun agl--continuation-symbol-indent ()
  "Return the column the current line\='s symbolic continuation should sit at.

The marker wraps the previous code line, so it indents one level under
it — unless that line is itself a wrap of the same logical line, in which
case the two align."
  (save-excursion
    (beginning-of-line)
    (if (not (agl--goto-previous-code-line))
        0
      (let ((previous (current-indentation)))
        (if (or agl--crossed-verbatim-region (agl--continuation-symbol-line-p))
            previous
          (+ previous agl-indent-offset))))))

(defun agl--operator-continuation-line-p ()
  "Return non-nil if this line begins with an operator taking a left operand.

That is an `agl--leading-operator-line-p' one spaced from its operand, a `.\='
projection or a word operator: one written against its operand, as in
`-n\=', is a prefix."
  (and (agl--leading-operator-line-p)
       (save-excursion
         (beginning-of-line)
         (skip-chars-forward " \t")
         (cond
          ((eq (char-after) ?.) (looking-at-p "\\.[[:alpha:]_]"))
          ((looking-at-p agl--word-operator-re))
          (t
           (while (or (agl--operator-name-char-p (char-after))
                      (eq (char-after) ?:))
             (forward-char 1))
           (memq (char-after) '(?\s ?\t ?\n nil)))))))

(defun agl--operator-continuation-base ()
  "Return (COLUMN . CONTINUED-P) for the line this operator line may continue.

COLUMN is that of the statement above, or of its last line when that line is
itself such a continuation, as CONTINUED-P then says.  Nil unless the
current line begins with an operator and there is an operand above: the
first line of a suite continues nothing."
  (save-excursion
    (beginning-of-line)
    (let ((depth (car (syntax-ppss))))
      (when (and (agl--operator-continuation-line-p)
                 (agl--goto-previous-code-line))
        (let ((crossed agl--crossed-verbatim-region)
              state)
          (while (> (car (setq state (syntax-ppss (line-beginning-position))))
                    depth)
            (goto-char (nth 1 state))
            (beginning-of-line))
          (cond ((< (car state) depth)
                 ;; The line opening the bracket: its content column.
                 (goto-char (line-beginning-position 2))
                 (let ((column (agl--enclosing-bracket-column)))
                   (and column (cons column nil))))
                ((or crossed (not (agl--opens-suite-p (agl--logical-line-start))))
                 (if (and (agl--operator-continuation-line-p)
                          (/= (agl--logical-line-start) (line-beginning-position)))
                     (cons (current-indentation) t)
                   (cons (if (> depth 0)
                             ;; Layout is ignored here: align by sight.
                             (current-indentation)
                           (agl--logical-line-indentation))
                         nil)))))))))

(defun agl--operator-continuation-column ()
  "Return the column the current line would continue the one above at, or nil."
  (let ((base (agl--operator-continuation-base)))
    (when base
      (if (cdr base) (car base) (+ (car base) agl-indent-offset)))))

(defun agl--continues-above-p ()
  "Return non-nil if this line, where it stands, continues the statement above.

It must be indented under that statement, and either follow an operator
awaiting its operand or open with an operator while no block is open."
  (let ((column (current-indentation)))
    (save-excursion
      (beginning-of-line)
      (let ((dangling (agl--dangling-above-p)))
        (and (or dangling (agl--leading-operator-line-p))
             (agl--goto-previous-code-line)
             (let ((crossed agl--crossed-verbatim-region))
               (and (> column (agl--logical-line-indentation))
                    (or dangling crossed
                        (not (agl--opens-suite-p (agl--logical-line-start)))))))))))

(defun agl--first-word-p (word)
  "Return non-nil when WORD is the current line\='s first whole token."
  (save-excursion
    (agl--goto-code-start)
    (and (looking-at-p (regexp-quote word))
         (agl--ident-boundary-after-p (+ (point) (length word))))))

(defun agl--scope-closer-line-p ()
  "Return non-nil if the current line closes a scope region."
  (agl--first-word-p "end"))

(defun agl--declaration-line-p ()
  "Return non-nil if the current line\='s first token declares a module item."
  (save-excursion
    (agl--goto-code-start)
    (and (looking-at agl--declaration-keyword-re)
         (agl--ident-boundary-after-p (match-end 0))
         (not (save-excursion
                (goto-char (match-end 0))
                (skip-chars-forward " \t")
                (eq (char-after) ?:))))))

(defun agl--attribute-line-p ()
  "Return non-nil if the current line\='s first token is an attribute."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (eq (char-after) ?@)))

(defun agl--type-declaration-line-p ()
  "Return non-nil if the current line declares a record, enum, or exception."
  (and (string-match-p agl--type-declaration-re (agl--line-code)) t))

(defun agl--enum-declaration-line-p ()
  "Return non-nil if the current line declares an enum."
  (and (string-match-p agl--enum-declaration-re (agl--line-code)) t))

(defun agl--pipe-owner ()
  "Return `enum\=' or `other\=' for the construct the current `|\=' continues, or nil.

The owner is the nearest line above that is no deeper than the marker and
is neither a sibling `|\=' at its column nor the closer of a sibling\='s
bracket.  Deeper lines are the siblings\=' own fields, and are jumped over
through their parent.  A line at the marker\='s column that declares no enum
may be an enum\='s first member written without `|\=', so its parent is
asked too.  Siblings share the same owner, so reuse or cache that answer
for each sibling visited."
  (agl--memoized
   'pipe-owner
   (lambda ()
     (let ((column (current-indentation))
           (owner nil)
           (siblings nil)
           (more (agl--goto-previous-code-line)))
       (while (and more (null owner))
         (let ((indent (current-indentation)))
           (cond ((> indent column)
                  (let ((parent (agl--parent-line)))
                    (if parent (goto-char parent) (setq more nil))))
                 ((agl--closing-bracket-line-p)
                  (setq more (agl--goto-previous-code-line)))
                 ((and (= indent column) (agl--pipe-marker-line-p))
                  (let ((hit (agl--cache-get 'pipe-owner (point))))
                    (if hit
                        (setq owner (cdr hit) more nil)
                      (when agl--scan-cache (push (point) siblings))
                      (setq more (agl--goto-previous-code-line)))))
                 ((agl--enum-declaration-line-p) (setq owner 'enum))
                 ((let ((parent (and (= indent column) (agl--parent-line))))
                    (and parent (goto-char parent))))
                 (t (setq owner 'other)))))
       (dolist (pos siblings)
         (agl--cache-put 'pipe-owner pos owner))
       owner))))

(defun agl--enum-member-line-p ()
  "Return non-nil if the current line\='s `|\=' declares an enum member.

A `|\=' continues an `if\=' or a `case\=' as well, so the construct it
belongs to settles it (`agl--pipe-owner\=')."
  (and (agl--pipe-marker-line-p)
       (eq (agl--pipe-owner) 'enum)))

(defun agl--enum-member-column ()
  "Return the column the current line\='s enum member starts at, or nil.

The member starts at the first token after its `|\=': its name, or the
attribute prefixing it."
  (and (agl--enum-member-line-p)
       (save-excursion
         (beginning-of-line)
         (skip-chars-forward " \t")
         (forward-char 1)
         (skip-chars-forward " \t")
         (current-column))))

(defun agl--skip-attributes (end &optional blanks)
  "Move point past the attributes at it, up to END.

BLANKS are the characters skipped after each, by default newlines too."
  (while (and (eq (char-after) ?@) (< (point) end))
    (skip-chars-forward "^ \t\n(")
    (when (eq (char-after) ?\()
      (goto-char (or (ignore-errors (scan-lists (point) 1 0)) (point-max))))
    (skip-chars-forward (or blanks " \t\n"))))

(defun agl--attributes-only-p (end)
  "Return non-nil if only attributes stand between point and END."
  (save-excursion
    (agl--skip-attributes end)
    (>= (point) end)))

(defun agl--pending-member-column ()
  "Return the column of the enum member name the current line supplies, or nil.

A member may write attributes after its `|\=' and its name on a later
line, at the column of the first attribute."
  (save-excursion
    (beginning-of-line)
    (when (agl--goto-previous-code-line)
      (let ((end (agl--line-code-end))
            (column nil)
            (more t))
        (while more
          (goto-char (agl--logical-line-start))
          (cond ((setq column (agl--enum-member-column))
                 (move-to-column column)
                 (unless (and (eq (char-after) ?@) (agl--attributes-only-p end))
                   (setq column nil))
                 (setq more nil))
                (t (setq more (and (agl--attribute-line-p)
                                   (progn (skip-chars-forward " \t")
                                          (agl--attributes-only-p end))))
                   (when more
                     (beginning-of-line)
                     (setq more (agl--goto-previous-code-line)
                           end (agl--line-code-end))))))
        column))))

(defun agl--first-member-column ()
  "Return the column of this line\='s enum member written without `|\=', or nil."
  (and (not (agl--pipe-marker-line-p))
       (save-excursion
         (let ((parent (agl--parent-line)))
           (and parent
                (progn (goto-char parent) (agl--enum-declaration-line-p)))))
       (current-indentation)))

(defun agl--field-block-column ()
  "Return the column of the field block the current line may open, or nil.

An enum member declared by a bare name takes its fields in an indented
block, which hangs one level under the member rather than under its
`|\='.  A member whose payload is already written in parentheses takes no
block, and neither does a qualified one (`::Entry\=', `mod::Box[T]\='),
which references a record declared elsewhere."
  (let ((column (or (agl--enum-member-column)
                    (and (agl--pending-member-column) (current-indentation))
                    (agl--first-member-column)))
        (end (agl--line-code-end)))
    (when column
      (save-excursion
        (move-to-column column)
        ;; Step over the member\='s attributes; one whose arguments run past
        ;; this line leaves a bracket open, and the member is not bare.
        (agl--skip-attributes end)
        (and (< (point) end)
             (let ((member (buffer-substring-no-properties (point) end)))
               (and (string-match-p agl--bare-member-re member)
                    (not (string-match-p "::" member))))
             (+ column agl-indent-offset))))))

(defun agl--field-owner-line-p ()
  "Return non-nil if the current line declares something that takes fields."
  (or (agl--type-declaration-line-p)
      (agl--enum-member-line-p)
      (agl--pending-member-column)))

(defun agl--field-attribute-p ()
  "Return non-nil when the current line\='s attribute prefixes a field.

A `record\=', `enum\=', or `exception\=' body holds fields rather than
declarations, and so does an enum member\='s field block, so an attribute
written in one prefixes a field.  The body is recognized from its header:
the nearest line above the attribute that is indented less than the line
it follows, or that line itself when the attribute opens the body.

The walk stops at that line whether or not it declares a type.  Going on
past it would leave the body altogether and reach the declarations
around it, and any record or exception among those would claim an
attribute that prefixes something else entirely."
  (save-excursion
    (beginning-of-line)
    (when (agl--goto-previous-code-line)
      (or (agl--field-owner-line-p)
          (let ((header (agl--parent-line)))
            (and header
                 (progn (goto-char header)
                        (agl--field-owner-line-p))))))))

(defun agl--inner-attribute-line-p ()
  "Return non-nil if the current line\='s first token is an inner attribute `@!\='."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (looking-at-p "@!")))

(defun agl--attribute-indent ()
  "Return the column this line\='s attribute should sit at.

An inner attribute is a header item of the module or region enclosing it
and stands where a declaration there does, never as a field\='s prefix.

An attribute stands immediately above what it prefixes and takes that
line\='s column, so it is placed as the declaration below it will be —
except inside a record, enum, or exception body, where what follows is a
field and the body\='s level carries over."
  (if (and (not (agl--inner-attribute-line-p)) (agl--field-attribute-p))
      (agl--carried-over-indent)
    (agl--declaration-indent)))

(defun agl--enclosing-region-line (declaration)
  "Return the start of the line anchoring the region enclosing this line, or nil.

The region is found structurally, by walking back over the preceding
code lines and letting each `end\=' skip the `scope\=' it already closed:
the enclosing indentation cannot name it, since a region\='s last item may
itself be a `record\=' or `case\=' header whose own body is deeper.

The anchor is the region\='s `scope\=' header.  With DECLARATION non-nil it
may instead be a declaration already written at the region\='s level.  The
walk stops at any line whose own answer is memoized, and the answer at an
`end\=' is the `scope\=' header it closes."
  (let ((kind (if declaration 'region-declaration 'region)))
    (agl--memoized
     kind
     (lambda ()
       (let ((anchor nil)
             (resume t))
         (while resume
           (let ((hit (agl--cache-get kind (point))))
             (cond (hit (setq anchor (cdr hit) resume nil))
                   ((not (agl--goto-previous-code-line)) (setq resume nil))
                   ((agl--scope-closer-line-p)
                    (let ((header (agl--enclosing-region-line nil)))
                      (if header (goto-char header) (setq resume nil))))
                   ((agl--first-word-p "scope") (setq anchor (point) resume nil))
                   ((and declaration (agl--declaration-line-p)
                         (not (agl--written-in-member-block-p)))
                    (setq anchor (point) resume nil)))))
         anchor)))))

(defun agl--enclosing-region-column (declaration)
  "Return the column the region enclosing the current line places, or nil.

With DECLARATION nil the answer is the region header\='s own column, which
is where its `end\=' belongs.  With DECLARATION non-nil it is where the
region\='s items belong, so a header reports one level in and a declaration
already written at that level reports its own column."
  (let ((anchor (agl--enclosing-region-line declaration)))
    (when anchor
      (save-excursion
        (goto-char anchor)
        (+ (current-indentation)
           (if (and declaration (agl--first-word-p "scope")) agl-indent-offset 0))))))

(defun agl--scope-closer-indent ()
  "Return the column this line\='s `end\=' should sit at.

An `end\=' closes the nearest scope region still open above it and stands
at that region header\='s own column."
  (or (agl--enclosing-region-column nil) 0))

(defconst agl--member-header-re "\\`[ \t]*\\(?:\\(?:builtin[ \t]+\\)?trait\\|instance\\)[ \t[{]"
  "Regexp matching the start of a trait or instance header line.")

(defconst agl--instance-value-re "\\`[ \t]*instance[ \t]+def[ \t]"
  "Regexp matching the start of an `instance def' line, whose body is a value.")

(defun agl--member-header-line-p ()
  "Return non-nil if this line opens a trait or instance member block."
  (let ((code (agl--line-code)))
    (and (string-match-p agl--member-header-re code)
         (not (string-match-p agl--instance-value-re code))
         (agl--opens-block-p))))

(defun agl--member-block-of-line ()
  "Return (COLUMN . TRAIT-P) for the member block this line heads or lies in.

Nil when no trait or instance block encloses it.  The header is the
nearest enclosing line, this logical line included, so the walk follows
the chain of enclosing lines."
  (agl--memoized
   'member-block
   (lambda ()
     (goto-char (agl--logical-line-start))
     (cond ((agl--member-header-line-p)
            (cons (+ (current-indentation) agl-indent-offset)
                  (not (agl--first-word-p "instance"))))
           ((zerop (current-indentation)) nil)
           (t (let ((parent (agl--parent-line)))
                (when parent
                  (goto-char parent)
                  (agl--member-block-of-line))))))))

(defun agl--member-block ()
  "Return (COLUMN . TRAIT-P) for the trait or instance block above, or nil.

COLUMN is where the block\='s members sit and TRAIT-P tells a trait from an
instance.  The previous code line is either the header or lies inside
its block, at any depth."
  (save-excursion
    (beginning-of-line)
    (when (agl--goto-previous-code-line)
      (agl--member-block-of-line))))

(defun agl--member-block-column-of-line ()
  "Return the column of the trait or instance block this line belongs to.

Nil unless the line is a `def\=' or an attribute written inside such a block.
The line\='s own indentation is not consulted, so this is where it belongs."
  (and (or (agl--first-word-p "def") (agl--attribute-line-p))
       (car (agl--member-block))))

(defun agl--written-in-member-block-p (&optional trait-only)
  "Return non-nil if this `def\=' or attribute stands at its member column.

A line indented elsewhere, such as a top-level declaration after the
block, is not one of its members.  With TRAIT-ONLY, the block must be a
trait\='s."
  (and (or (agl--first-word-p "def") (agl--attribute-line-p))
       (let ((block (agl--member-block)))
         (and block
              (or (cdr block) (not trait-only))
              (= (car block) (current-indentation))))))

(defun agl--trait-signature-line-p ()
  "Return non-nil if the current line is a `def\=' written as a trait\='s member.

Without `=\=', it is a signature, or a default whose body is a suite
written on the lines below; an instance member always owns its body."
  (and (agl--first-word-p "def")
       (agl--written-in-member-block-p t)))

(defun agl--declaration-indent ()
  "Return the column this line\='s declaration should sit at.

A module-level declaration belongs to the module root or to a scope
region, never to a block body, so it returns to the level of the region
enclosing it — named by the region\='s header or by a declaration already
written there.  A member, a `def\=' or an attribute, written inside a
trait or instance block stays at the block\='s level instead."
  (or (agl--member-block-column-of-line)
      (agl--enclosing-region-column t)
      0))

(defun agl--pipe-marker-line-p ()
  "Return non-nil if the current line begins with a `|\=' branch marker."
  (and (agl--branch-marker-line-p)
       (save-excursion
         (beginning-of-line)
         (skip-chars-forward " \t")
         (eq (char-after) ?|))))

(defconst agl--marker-opener-alist
  '(("else" ("if") ("else"))
    ("catch" ("try") ("catch"))
    ("finally" ("try") ("catch"))
    ("until" ("for" "while" "do") ("until"))
    ("done" ("for" "while" "do") ("done")))
  "For each word marker, (MARKER OPENERS SIBLINGS).

OPENERS are the header keywords the marker continues; SIBLINGS are the
markers that may stand between it and its header and already sit at the
column it belongs to — a `finally\=' follows the `catch\=' clauses of
its `try\='.

`|\=' is absent: it introduces a branch of whatever construct encloses it
— an `if\=', a `case\=', an `enum\=' — so its owner is found by position
rather than by name.")

(defun agl--line-first-word ()
  "Return the current line\='s first word, or nil when it starts otherwise.

The word must be a whole AgL token: `done-with\=' is one identifier that
merely begins with the letters of a marker."
  (save-excursion
    (beginning-of-line)
    (skip-chars-forward " \t")
    (when (looking-at "[a-z]+")
      (let ((word (match-string-no-properties 0)))
        (and (agl--ident-boundary-after-p (match-end 0)) word)))))

(defun agl--word-marker-owner (marker)
  "Return the column of the construct MARKER continues, or nil.

MARKER is `else\=', `catch\=', `finally\=', `until\=', or `done\=',
each of which names the headers it can continue, so the owner is found
by walking out through the lines that enclose this one — those at a
strictly smaller indentation than any seen so far — to the nearest such
header.  A construct nested in the body passed on the way is never one
of them, which is what the enclosing walk buys over stopping at the
first shallower line.

A sibling clause met on the way — one `try\=' takes several `catch\='
clauses, and its `finally\=' follows them — marks where this one
belongs, but only if no header is found further out: the outermost
sibling met is the fallback, since inner ones may belong to a construct
nested inside the one being continued."
  (let* ((entry (cdr (assoc marker agl--marker-opener-alist)))
         (openers (car entry))
         (siblings (cadr entry))
         (lines (agl--enclosing-lines))
         (sibling nil)
         (column nil))
    (save-excursion
      (while (and lines (null column))
        (goto-char (pop lines))
        (let ((word (agl--line-first-word)))
          (cond ((member word openers) (setq column (current-indentation)))
                ((member word siblings) (setq sibling (current-indentation)))))))
    (or column sibling)))

(defun agl--positional-owner (pipe)
  "Return (INDENT . OPENS-BLOCK) for the construct a branch marker continues.

The marker's own column is whatever the user has typed so far, so it is
not used.  The search starts from the previous code line: when that line
opens a suite it IS the construct's header, and otherwise the header is
the nearest preceding line indented less than it.

PIPE is non-nil when the marker being placed is a `|\='.  A `|\=' whose
search lands on another `|\=' has found a sibling branch rather than a
header, and siblings share a column: the branch that came first already
stands where this one belongs, whether it opened a suite of its own or
not."
  (save-excursion
    (when (agl--goto-previous-code-line)
      (cond
       ((and pipe (agl--pipe-marker-line-p)) (cons (current-indentation) nil))
       ((agl--opens-block-p) (cons (agl--logical-line-indentation) t))
       (t
        (let ((parent (agl--parent-line)))
          (if (null parent)
              (cons 0 nil)
            (goto-char parent)
            (cons (current-indentation)
                  (if (and pipe (agl--pipe-marker-line-p)) nil (agl--opens-block-p))))))))))

(defun agl--branch-marker-indent ()
  "Return the column the current line's branch marker should sit at.

A `|' introduces a branch inside the construct's body, so it indents one
level under a header that opens a suite.  The word markers `else',
`catch', `finally', `until', and `done' close or continue the construct
itself and align with its header, which they name: only when no such
header stands above them is the header guessed from position instead."
  (let ((pipe (agl--pipe-marker-line-p)))
    (or (and (not pipe) (agl--word-marker-owner (agl--line-first-word)))
        (let* ((owner (agl--positional-owner pipe))
               (indent (or (car owner) 0))
               (opens (cdr owner)))
          (if (and pipe opens) (+ indent agl-indent-offset) indent)))))

(defun agl--block-opener-symbol-p (code start)
  "Return non-nil when CODE ends with a symbolic suite introducer.

CODE is the current line\='s code text taken from buffer position START, so
a match\='s index in CODE is also its position in the buffer.  The
introducer must be an operator token in its own right
\(`agl--standalone-token-start-p'): `a->' is one identifier whose `->'
never lexes apart, the `=' ending `>=' or `!=' continues that operator
instead of assigning, and a `=' or `:' appearing as ordinary text inside
a still-open `$' verbatim payload on the same line is not code at all."
  (and (string-match agl--block-opener-symbol-re code)
       (agl--standalone-token-start-p (+ start (match-beginning 0)))))

(defun agl--block-opener-keyword-p (code start)
  "Return non-nil when CODE ends with a keyword suite introducer.

CODE and START are as in `agl--block-opener-symbol-p'.  An identifier
consumes the keyword\='s letters when they merely end a longer name, so the
match counts only where it begins a token (`registry' is not `try')."
  (and (string-match agl--block-opener-keyword-re code)
       (agl--ident-boundary-before-p (+ start (match-beginning 0)))))

(defun agl--verbatim-opener-p (code start)
  "Return non-nil when CODE ends with a `$' verbatim opener carrying no payload.

CODE and START are as in `agl--block-opener-symbol-p'; such an opener owns
the indented block that follows it.  The `$' must begin a token in its own
right (`agl--standalone-token-start-p'): inside an identifier or an
operator-name run (`ask$', `<$>', `|$') it is an ordinary constituent
rather than an opener, and a `$' written as ordinary text inside a
still-open verbatim payload earlier on the same line (`exec $ echo
price $') is payload content, not a second opener."
  (and (string-match agl--verbatim-block-opener-re code)
       (agl--standalone-token-start-p (+ start (match-beginning 0)))))

(defun agl--header-code (start)
  "Return the code from the statement at START through the current line.

Attributes are left out and brackets are emptied, so only the header\='s own
words and symbols remain."
  (save-excursion
    (let ((last (line-beginning-position))
          (parts nil))
      (goto-char start)
      (agl--goto-code-start)
      (while (let ((end (agl--line-code-end))
                   (from (point)))
               (while (< (point) end)
                 (let ((close (and (memq (char-after) '(?\( ?\[ ?\{))
                                   (not (nth 3 (save-excursion (syntax-ppss))))
                                   (ignore-errors (scan-lists (point) 1 0)))))
                   (if (not close)
                       (forward-char 1)
                     ;; Keep both brackets and drop what they hold.
                     (push (buffer-substring-no-properties from (1+ (point))) parts)
                     (goto-char close)
                     (setq from (1- close)
                           end (agl--line-code-end)))))
               (push (buffer-substring-no-properties from (max from (point))) parts)
               (and (< (line-beginning-position) last)
                    (zerop (forward-line 1))))
        (push " " parts)
        (skip-chars-forward " \t"))
      (string-trim-right (apply #'concat (nreverse parts))))))

(defun agl--block-header-p (code)
  "Return non-nil when CODE is a declaration or compound-statement header.

CODE is a statement\='s `agl--header-code'.  A header owns a block only when
its body is not written inline, and only when the declaration has a body at
all: a bare modifier, a `builtin def', an `extern def', and a record or
enum whose members are written inline own nothing that follows them."
  (and (string-match agl--block-header-re code)
       (let ((end (match-end 0)))
         (and (or (= end (length code))
                  (memq (aref code end) agl--ident-stop-char-list))
              (not (string-match-p "\\`[ \t]*:" (substring code end)))))
       (not (string-match-p "=[ \t]*[^ \t]" code))
       (not (string-match-p "\\`\\(?:for\\|while\\)\\_>.*\\_<do\\_>.+\\_<done\\_>[ \t]*\\'" code))
       (not (string-match-p agl--modifier-only-re code))
       (not (string-match-p agl--body-less-declaration-re code))
       (not (string-match-p agl--marker-builtin-trait-re code))
       (or (not (string-match-p agl--type-declaration-re code))
           (string-match-p agl--type-header-re code))))

(defun agl--header-statement-code (start)
  "Return the `agl--header-code' of the statement at START if it opens a header.

Nil otherwise, without reading the lines of a statement that is none."
  (or (cdr (agl--cache-get 'inline-header start))
      (when (save-excursion
              (goto-char start)
              (string-match-p agl--block-header-re (agl--line-code)))
        (let* ((first (save-excursion
                        (goto-char start)
                        (agl--header-code start)))
               (code (if (string-match-p "=[ \t]*[^ \t]" first)
                         first
                       (agl--header-code start))))
          ;; Once the body starts inline, later lines cannot open a suite.
          (when (string-match-p "=[ \t]*[^ \t]" code)
            (agl--cache-put 'inline-header start code))
          code))))

(defun agl--introducer-line-p ()
  "Return non-nil if the current line\='s code ends with a suite introducer."
  (let* ((start (line-beginning-position))
         (code (buffer-substring-no-properties start (agl--line-code-end))))
    (or (agl--block-opener-symbol-p code start)
        (agl--block-opener-keyword-p code start)
        (agl--verbatim-opener-p code start))))

(defun agl--opens-suite-p (start)
  "Return non-nil if only a suite can follow the statement from START to this line.

The line ends with a suite introducer, or the statement is a declaration
header or a `do\=' with its bound.  An unfinished `if\=', `case\=', `for\=' or
`while\=' header is not: its condition may go on."
  (or (agl--introducer-line-p)
      ;; A loop bound ends its line without being an introducer.
      (string-match-p "\\_<do[ \t]*\\[.*\\][ \t]*\\'"
                      (buffer-substring-no-properties
                       (line-beginning-position) (agl--line-code-end)))
      (and (not (save-excursion
                  (goto-char start)
                  (agl--goto-code-start)
                  (looking-at-p
                   (concat (regexp-opt '("for" "while" "if" "case")) "\\_>"))))
           (let ((code (agl--header-statement-code start)))
             (and code (agl--block-header-p code))))))

(defun agl--opens-block-p ()
  "Return non-nil if the current line opens a nested block.

A line opens a block when its code ends with a suite introducer, or when
the statement it ends is a declaration or compound-statement header with no
inline body.  A trait\='s member signature owns nothing: a member with a body
ends in `=\=' or carries it inline."
  (and (string-match-p "[^ \t]" (buffer-substring-no-properties
                                 (line-beginning-position) (agl--line-code-end)))
       (or (agl--introducer-line-p)
           (let* ((start (agl--logical-line-start))
                  (code (agl--header-statement-code start)))
             (and code
                  (agl--block-header-p code)
                  (not (save-excursion
                         (goto-char start)
                         (agl--trait-signature-line-p))))))))

(defun agl--carried-over-indent ()
  "Return the column carried over from the line above the current one.

The previous logical line sets the level: its own when it opens nothing,
and one `agl-indent-offset\=' deeper when it opens a block.  An enum
member that can still take a field block places that block itself.  A
`$' verbatim payload IS its opener\='s block, so crossing one returns to
the opener\='s level rather than nesting under it."
  (save-excursion
    (beginning-of-line)
    (cond
     ((agl--pending-member-column))
     ((not (save-excursion (agl--goto-previous-code-line))) 0)
     (t
      (let* ((operator (agl--leading-operator-line-p))
             (previous (progn
                         (agl--goto-previous-code-line)
                         (if (and operator
                                  (agl--leading-operator-line-p)
                                  (/= (agl--logical-line-start) (line-beginning-position)))
                             ;; Operator lines align under one another.
                             (current-indentation)
                           (agl--logical-line-indentation)))))
        (cond ((and agl--crossed-verbatim-region
                    (not (agl--attribute-line-p)))
               previous)
              ((agl--field-block-column))
              ((and (or (not operator)
                        (agl--opens-suite-p (agl--logical-line-start)))
                    (agl--opens-block-p))
               (+ previous agl-indent-offset))
              (t previous)))))))

(defun agl-calculate-indent ()
  "Return the column `agl-indent-line' should indent the current line to."
  (let ((case-fold-search nil))  ; AgL keywords are case-sensitive
    (save-excursion
      (beginning-of-line)
      (cond
       ;; Inside a bracket the logical line continues.
       ((agl--enclosing-bracket-column))
       ;; An operand owed to the line above comes before what its spelling says.
       ((agl--dangling-above-p)
        (agl--goto-previous-code-line)
        (+ (agl--logical-line-indentation) agl-indent-offset))
       ;; A scope closer aligns with the region header it closes.
       ((agl--scope-closer-line-p) (agl--scope-closer-indent))
       ;; A branch marker aligns with the construct it continues.
       ((agl--branch-marker-line-p) (agl--branch-marker-indent))
       ;; A symbolic continuation wraps the line above rather than opening a block.
       ((agl--continuation-symbol-line-p) (agl--continuation-symbol-indent))
       ;; A module-level declaration returns to the region that encloses it.
       ((agl--declaration-line-p) (agl--declaration-indent))
       ;; An attribute is placed as the line it prefixes will be.
       ((agl--attribute-line-p) (agl--attribute-indent))
       (t (agl--carried-over-indent))))))

(defun agl--enclosing-levels ()
  "Return the columns of the blocks enclosing the current line, deepest first.

These are the strictly decreasing indentations of the preceding code
lines: each is a column some enclosing line actually sits at, which is
what makes it a column this line may legally return to.  A layout
language takes each body\='s level from that body\='s first line, so a body
may be indented by more than `agl-indent-offset\=' and the enclosing
levels cannot be derived arithmetically from it."
  (save-excursion
    (mapcar (lambda (line) (goto-char line) (current-indentation))
            (agl--enclosing-lines))))

(defun agl--trait-signature-body-column ()
  "Return the column a suite body would take under the trait member above, or nil."
  (save-excursion
    (beginning-of-line)
    (when (and (agl--goto-previous-code-line)
               (progn (goto-char (agl--logical-line-start))
                      (agl--trait-signature-line-p)))
      (+ (current-indentation) agl-indent-offset))))

(defun agl--indent-levels ()
  "Return the candidate indentation columns for the current line.

The computed target comes first, then the body level under a trait
member signature, which may carry a suite body, then the column
continuing the line above with a leading operator, then each enclosing
level down to column zero: an indentation-sensitive language cannot know
which level a line belongs to once a block has ended, so TAB offers them
in turn."
  (let ((levels (list (agl-calculate-indent))))
    (dolist (column (list (agl--trait-signature-body-column)
                          (agl--operator-continuation-column)))
      (when (and column (not (memq column levels)))
        (setq levels (append levels (list column)))))
    (dolist (level (agl--enclosing-levels))
      (unless (memq level levels) (setq levels (append levels (list level)))))
    (unless (memq 0 levels) (setq levels (append levels (list 0))))
    levels))

(defun agl--indentation-settled-p ()
  "Return non-nil when the current line\='s indentation is already legal.

A line may sit at any enclosing level (`agl--indent-levels\='), and a line
that starts a nested body may sit at any column deeper than that body\='s
header: the first line is what chooses the level, so re-indenting it to
the one computed target would rewrite well-formatted source.  That holds
for a block body, for an enum member\='s field block, for a line continuing
the statement above (`agl--continues-above-p\='), and equally for a
`|\=' branch, whose markers commonly align under an inline first marker
\(`if | a => x\=').  The terminators `else\=', `catch\=', `finally\=',
`until\=', `done\=' and `end\=' continue or close the construct itself
rather than opening a body, so they stay subject to the levels above."
  (let ((column (current-indentation)))
    (or (memq column (agl--indent-levels))
        (agl--continues-above-p)
        (save-excursion
          (beginning-of-line)
          (and (agl--goto-previous-code-line)
               ;; A crossed literal may be an attribute\='s, before a header.
               (or (not agl--crossed-verbatim-region) (agl--attribute-line-p))
               (or (and (> column (agl--logical-line-indentation))
                        (or (agl--opens-block-p) (agl--field-block-column)
                            (string-match-p agl--inline-bare-member-re
                                            (agl--line-code))))
                   (let ((start (agl--logical-line-start)))
                     (unless (= start (line-beginning-position))
                       (goto-char start)
                       (and (> column (current-indentation))
                            (agl--member-header-line-p)))))))
        (save-excursion
          (beginning-of-line)
          (and (agl--pipe-marker-line-p)
               (let ((owner (agl--positional-owner t)))
                 (and owner (> column (car owner)))))))))

;; ---------------------------------------------------------------------------
;; Commands
;; ---------------------------------------------------------------------------

(defun agl-indent-line (&optional previous)
  "Indent the current line as AgL code.

With PREVIOUS non-nil (a repeated TAB), cycle to the next candidate
level instead of re-applying the computed one.  A line inside a `$'
verbatim payload or a multi-line template is left untouched: its text is
verbatim."
  (interactive)
  (let ((case-fold-search nil))  ; AgL keywords are case-sensitive
    (unless (agl--opaque-line-p)
      (let* ((levels (agl--indent-levels))
             (current (current-indentation))
             (target (if (not previous)
                         (car levels)
                       (or (cadr (member current levels)) (car levels))))
             (offset (- (current-column) current)))
        (indent-line-to target)
        (when (> offset 0) (forward-char (min offset (- (line-end-position) (point)))))))))

(defun agl-indent-line-function ()
  "`indent-line-function' for `agl-mode', cycling on a repeated TAB."
  (agl-indent-line (and (eq last-command 'indent-for-tab-command)
                        (eq this-command 'indent-for-tab-command))))

(defun agl--marker-just-completed-p ()
  "Return non-nil when the last key completed a branch marker or `end\='.

The marker is matched here rather than through a predicate, so the check
never depends on `match-data' surviving another call."
  (let ((end (point)))
    (save-excursion
      (beginning-of-line)
      (skip-chars-forward " \t")
      (and (looking-at agl--marker-or-closer-re)
           (= end (match-end 0))
           (or (eq (char-after) ?|)
               (agl--ident-boundary-after-p (match-end 0)))))))

(defun agl--declaration-just-opened-p ()
  "Return non-nil when the last key ended a line\='s declaration keyword.

The trigger is the whitespace after the keyword rather than its last
letter: an AgL name may begin with those letters and go on
(`default-tasks-dir' is one name), and the separator is the first character
that tells the keyword from such a name."
  (and (memq last-command-event '(?\s ?\t))
       (string-match-p (concat "\\`[ \t]*" agl--declaration-keyword-re "[ \t]\\'")
                       (buffer-substring-no-properties
                        (line-beginning-position) (point)))))

(defun agl--attribute-just-opened-p ()
  "Return non-nil when the last key opened an attribute on this line.

`@\=' begins an attribute and begins nothing else, so unlike a declaration
keyword it needs no separator to tell it from a name: the keystroke
itself settles which construct the line is."
  (and (eq last-command-event ?@)
       (string-match-p "\\`[ \t]*@\\'"
                       (buffer-substring-no-properties
                        (line-beginning-position) (point)))))

(defun agl--closer-just-typed-p ()
  "Return non-nil when the last key closed a bracket at the line\='s head.

A closer returns to the line that opened its bracket, and like `@\=' it
names its own construct: nothing else starts a line with it."
  (and (memq last-command-event '(?\) ?\] ?}))
       (agl--closing-bracket-line-p)
       (= (point) (save-excursion
                    (beginning-of-line)
                    (skip-chars-forward " \t")
                    (1+ (point))))))

(defun agl--modifier-only-line-p ()
  "Return non-nil when the current line carries a lone declaration modifier."
  (string-match-p agl--modifier-only-re
                  (buffer-substring-no-properties
                   (line-beginning-position) (agl--line-code-end))))

(defun agl--place-preceding-modifier-line ()
  "Place the lone modifier line the newline just ended, if that is one.

`electric-indent-inhibit\=' keeps RET from re-indenting the line it ends,
because a body line has several legal columns and the one already there
is the user\='s.  A line holding nothing but `builtin\=', `extern\=', or
`program\=' is not such a line: the grammar settles its level, and being
whole words with nothing after them they are never followed by the
separator that places a declaration keyword as it is typed.

Returns non-nil when a line moved."
  (save-excursion
    (when (and (zerop (forward-line -1))
               (not (agl--opaque-line-p))
               (agl--modifier-only-line-p))
      (let ((target (agl-calculate-indent)))
        (unless (= target (current-indentation))
          (indent-line-to target)
          t)))))

(defun agl-indent-post-self-insert ()
  "Re-indent the current line once its first token settles where it belongs.

Typing `|\=' or `@\=' at the start of a line, finishing one of the words
`else\=', `catch\=', `finally\=', `until\=', `done\=', or `end\=' there,
or separating a declaration keyword such as `def\=' from the name after
it all decide which construct the line belongs to, so the line is
re-indented immediately.  A newline settles the lone modifier line it
ends, which no keystroke of its own ever will, and the line it opens
then follows."
  (let ((case-fold-search nil))  ; AgL keywords are case-sensitive
    (when (and (eq major-mode 'agl-mode)
               (not (agl--opaque-line-p)))
      (cond ((eq last-command-event ?\n)
             (when (agl--place-preceding-modifier-line)
               (agl-indent-line)))
            ((or (agl--marker-just-completed-p)
                 (agl--declaration-just-opened-p)
                 (agl--attribute-just-opened-p)
                 (agl--closer-just-typed-p))
             (agl-indent-line))))))

(defun agl-indent-region (start end)
  "Indent each line between START and END as AgL code.

A line whose indentation is already one of the valid levels is left
alone.  Significant indentation means a line that ends a block has
several legal columns, and a block body may be indented by more than one
level, so re-indenting every line to one computed target would rewrite
well-formatted source; `agl-indent-line' still applies that target when
the user asks for it on a single line.

END is tracked with a marker because re-indenting a line changes how
long it is: shortening one moves every later position, and a fixed END
would then sit past the end of the buffer, leaving the walk unable to
reach it."
  (let ((case-fold-search nil)  ; AgL keywords are case-sensitive
        (limit (copy-marker end))
        (agl--scan-cache (make-hash-table)))
    (save-excursion
      (goto-char start)
      (beginning-of-line)
      (while (< (point) limit)
        (unless (or (agl--opaque-line-p) (agl--line-empty-p)
                    (agl--indentation-settled-p))
          (indent-line-to (agl-calculate-indent)))
        (forward-line 1)))
    (set-marker limit nil)))

(provide 'agl-indent)
;;; agl-indent.el ends here
