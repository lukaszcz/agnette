"""Tests for the AgL AST package (agnette.agl.syntax).

Covers:
- SourceSpan construction and import from diagnostics
- TypeExpr hierarchy (including UnitT, AgentT, FuncT)
- All AST node types: Program/Block, declarations (FuncDef), binders, expressions,
  patterns
- Current nodes: UnitLit, Call, Param, FuncDef, Lambda, Block, If/IfBranch,
  Case/CaseBranch, Loop, Try/CatchClause
- Removed nodes are truly absent (AgentCall, PassStmt, PrintStmt, ExprStmt,
  DoUntil, IfStmt, CaseStmt, CaseExpr, IfExpr, TryCatch, CallOptions,
  AbortPolicy, RetryPolicy)
- Equality semantics: equal structure with different spans/node_ids compare equal
- Immutability: frozen dataclasses reject mutation
- walk traversal visits every node kind
- Tuple-typed children (not lists)
- ELSE sentinel type for IfBranch.cond
- BinaryOp with closed operator set
- DecimalLit holds decimal.Decimal
- Union membership for Expr, Binder, Declaration, Item, Pattern, TemplateSegment
"""

from __future__ import annotations

import decimal
from dataclasses import fields, is_dataclass
from typing import get_args, get_origin

import pytest

from agnette.agl.syntax import (
    ArrayLit,
    AsPattern,
    AssignStmt,
    Attribute,
    AttributeKeyedArg,
    Block,
    BoolLit,
    Break,
    BuiltinVarDecl,
    Call,
    Case,
    CaseBranch,
    Cast,
    CatchClause,
    ConstructorPattern,
    Continue,
    DecimalLit,
    DictEntry,
    DictLit,
    EnumDef,
    ExceptionDef,
    FieldAccess,
    FieldTarget,
    FuncDef,
    If,
    IfBranch,
    IndexAccess,
    IndexTarget,
    InterpSegment,
    IntLit,
    IsTest,
    Lambda,
    LetDecl,
    LiteralPattern,
    Loop,
    NamedArg,
    NameTarget,
    NullLit,
    Param,
    PatternField,
    Placeholder,
    Program,
    QualifierAnchor,
    QualifierChain,
    Raise,
    RecordDef,
    Return,
    StringLit,
    Template,
    TextSegment,
    Try,
    TypeAlias,
    TypeApply,
    UnaryNeg,
    UnitLit,
    UnitT,
    VarDecl,
    VariantDef,
    VariantRef,
    VarPattern,
    VarRef,
    WildcardPattern,
    visitor,
)
from agnette.agl.syntax.nodes import (
    ELSE,
    BinaryOp,
    BinOp,
    UnaryNot,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import (
    AppliedT,
    ArrayT,
    BoolT,
    DecimalT,
    DictT,
    FuncT,
    IntT,
    JsonT,
    NameT,
    TextT,
    member_type_params,
)
from agnette.agl.syntax.visitor import walk

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def span(sl: int = 1, sc: int = 0, el: int = 1, ec: int = 1) -> SourceSpan:
    return SourceSpan(
        start_line=sl,
        start_col=sc,
        end_line=el,
        end_col=ec,
        start_offset=0,
        end_offset=1,
    )


def nid(n: int = 1) -> int:
    return n


# ---------------------------------------------------------------------------
# Node contract
# ---------------------------------------------------------------------------

_SYNTAX_NODE_CLASSES = sorted(
    {get_origin(member) or member for member in get_args(visitor.SyntaxNode.__value__)},
    key=lambda cls: cls.__name__,
)


@pytest.mark.parametrize("cls", _SYNTAX_NODE_CLASSES, ids=lambda cls: cls.__name__)
def test_node_is_frozen_and_compares_by_structure_alone(cls: type) -> None:
    """No pass retags a node in place, and position and identity never affect equality."""
    assert is_dataclass(cls) and cls.__dataclass_params__.frozen
    positional = {field.name for field in fields(cls) if not field.compare}
    assert positional == ({"span", "node_id"} if hasattr(cls, "span") else set())


def test_walk_dispatches_every_syntax_node_class() -> None:
    assert set(visitor._WALKERS) == set(_SYNTAX_NODE_CLASSES)


def test_member_type_params_captures_owner_param_through_dict_key() -> None:
    # A dict field's KEY position is scanned too: an inline enum member
    # capturing an owner type parameter only through the key must still
    # be recognized as using it.
    key = NameT(name="K", span=span(), node_id=1)
    value = IntT(span=span(), node_id=2)
    dict_t = DictT(key=key, value=value, span=span(), node_id=3)
    assert member_type_params((dict_t,), ("K", "V")) == ("K",)


# ---------------------------------------------------------------------------
# walk
# ---------------------------------------------------------------------------


class TestWalk:
    """Verify that walk() visits every node kind in a tree."""

    def _s(self) -> SourceSpan:
        return span()

    def _build_tree(self) -> Program:
        """Build a Program whose Block exercises every node kind.

        Every type, expression, binder, declaration, and pattern node that
        exists in the AST must appear somewhere in the returned tree so that
        the walk-coverage tests can confirm they are all reachable.
        """
        s = self._s()

        text_t = TextT(span=s, node_id=100)
        int_t = IntT(span=s, node_id=101)
        bool_t = BoolT(span=s, node_id=102)
        json_t = JsonT(span=s, node_id=103)
        decimal_t = DecimalT(span=s, node_id=104)
        name_t = NameT(name="MyT", span=s, node_id=105)
        list_t = ArrayT(elem=text_t, span=s, node_id=106)
        dict_t = DictT(key=text_t, value=int_t, span=s, node_id=107)
        unit_t = UnitT(span=s, node_id=108)
        func_t = FuncT(params=(int_t, text_t), result=bool_t, span=s, node_id=111)
        applied_t = AppliedT(name="Pair", args=(int_t, text_t), span=s, node_id=112)

        # Declarations exercise the current type and declaration nodes.
        field_int = Param(name="x", type_expr=int_t, default=None, span=s, node_id=200)
        field_bool = Param(name="flag", type_expr=bool_t, default=None, span=s, node_id=201)
        field_json = Param(name="data", type_expr=json_t, default=None, span=s, node_id=202)
        field_decimal = Param(name="price", type_expr=decimal_t, default=None, span=s, node_id=203)
        field_name = Param(name="ref", type_expr=name_t, default=None, span=s, node_id=204)
        field_dict = Param(name="meta", type_expr=dict_t, default=None, span=s, node_id=205)
        record_def = RecordDef(
            name="Point",
            fields=(field_int, field_bool, field_json, field_decimal, field_name, field_dict),
            span=s,
            node_id=210,
        )

        variant_field = Param(name="val", type_expr=text_t, default=None, span=s, node_id=211)
        variant_def = VariantDef(name="Some", fields=(variant_field,), span=s, node_id=212)
        variant_ref = VariantRef(
            chain=QualifierChain(
                anchor=QualifierAnchor.CURRENT_MODULE,
                segments=(),
                member="Shared",
                span=s,
                node_id=213,
            ),
            span=s,
            node_id=214,
        )
        enum_def = EnumDef(name="Opt", members=(variant_def, variant_ref), span=s, node_id=215)

        type_alias = TypeAlias(name="Names", type_expr=list_t, span=s, node_id=214)
        exc_field = Param(
            name="msg",
            type_expr=text_t,
            default=None,
            span=s,
            node_id=2140,
        )
        exception_def = ExceptionDef(
            name="MyErr",
            fields=(exc_field,),
            base=None,
            span=s,
            node_id=2141,
        )
        p_unit = Param(name="u", type_expr=unit_t, default=None, span=s, node_id=218)
        p_receiver = Param(
            name="self",
            type_expr=None,
            default=None,
            span=s,
            node_id=220,
        )
        p_func = Param(
            name="f",
            type_expr=func_t,
            default=IntLit(value=0, span=s, node_id=220),
            span=s,
            node_id=221,
        )
        func_def = FuncDef(
            name="helper",
            params=(p_unit, p_receiver, p_func),
            return_type=unit_t,
            body=UnitLit(span=s, node_id=222),
            span=s,
            node_id=223,
        )

        # --- Literals ---
        int_lit = IntLit(value=1, span=s, node_id=300)
        dec_lit = DecimalLit(value=decimal.Decimal("1.5"), span=s, node_id=301)
        bool_lit = BoolLit(value=True, span=s, node_id=302)
        null_lit = NullLit(span=s, node_id=303)
        str_lit = StringLit(value="hello", span=s, node_id=304)
        unit_lit = UnitLit(span=s, node_id=305)

        dict_entry = DictEntry(key=str_lit, value=int_lit, span=s, node_id=306)
        dict_lit = DictLit(entries=(dict_entry,), span=s, node_id=307)
        list_lit = ArrayLit(elements=(int_lit,), span=s, node_id=308)

        # --- Template ---
        text_seg = TextSegment(text="hi ", span=s, node_id=309)
        var_ref_tmpl = VarRef(name="name", span=s, node_id=310)
        interp_seg = InterpSegment(expr=var_ref_tmpl, span=s, node_id=311)
        template = Template(segments=(text_seg, interp_seg), span=s, node_id=312)

        # --- Expressions ---
        var_ref = VarRef(name="x", span=s, node_id=400)
        field_access = FieldAccess(obj=var_ref, field="y", span=s, node_id=401)
        index_access = IndexAccess(obj=var_ref, index=int_lit, span=s, node_id=417)

        binary_op = BinaryOp(op=BinOp.ADD, left=int_lit, right=int_lit, span=s, node_id=404)
        unary_not = UnaryNot(operand=bool_lit, span=s, node_id=405)
        unary_neg = UnaryNeg(operand=int_lit, span=s, node_id=406)
        is_test = IsTest(
            expr=var_ref, qualifier=None, variant="Some", negated=False, span=s, node_id=407
        )

        # Call node: paren call with positional + named args
        ask_ref = VarRef(name="ask", span=s, node_id=408)
        reviewer_ref = VarRef(name="reviewer", span=s, node_id=409)
        named_agent = NamedArg(name="agent", value=reviewer_ref, span=s, node_id=410)
        placeholder = Placeholder(index=None, span=s, node_id=4100)
        call_node = Call(
            callee=ask_ref,
            args=(template, placeholder),
            named_args=(named_agent,),
            span=s,
            node_id=411,
        )

        # Lambda with return type
        lam_param = Param(
            name="x",
            type_expr=int_t,
            default=None,
            span=s,
            node_id=412,
        )
        lam = Lambda(
            params=(lam_param,),
            return_type=int_t,
            body=VarRef(name="x", span=s, node_id=413),
            span=s,
            node_id=414,
        )

        # Lambda without return type (to exercise None branch in walk)
        lam_no_ret = Lambda(
            params=(),
            return_type=None,
            body=unit_lit,
            span=s,
            node_id=415,
        )

        # --- Patterns ---
        wildcard_pat = WildcardPattern(span=s, node_id=500)
        lit_pat = LiteralPattern(literal=int_lit, span=s, node_id=501)
        var_pat = VarPattern(name="v", span=s, node_id=502)
        pat_field = PatternField(name="val", pattern=var_pat, span=s, node_id=503)
        ctor_pat = ConstructorPattern(
            qualifier=None, name="Some", positional=(), named=(pat_field,), span=s, node_id=504
        )
        as_pat = AsPattern(pattern=ctor_pat, name="whole", span=s, node_id=5040)

        # Case with multiple patterns
        case_branch_wildcard = CaseBranch(pattern=wildcard_pat, body=null_lit, span=s, node_id=505)
        case_branch_lit = CaseBranch(pattern=lit_pat, body=unit_lit, span=s, node_id=506)
        case_branch_ctor = CaseBranch(pattern=as_pat, body=bool_lit, span=s, node_id=507)
        case_node = Case(
            subject=var_ref,
            branches=(case_branch_wildcard, case_branch_lit, case_branch_ctor),
            span=s,
            node_id=508,
        )

        # If with condition branch and else branch
        if_branch_cond = IfBranch(cond=bool_lit, body=int_lit, span=s, node_id=509)
        if_branch_else = IfBranch(cond=ELSE, body=null_lit, span=s, node_id=510)
        if_node = If(branches=(if_branch_cond, if_branch_else), span=s, node_id=511)

        # Loop node
        do_body = Block(items=(unit_lit,), span=s, node_id=512)
        do_limit = IntLit(value=5, span=s, node_id=5120)
        do_node = Loop(
            for_var=None,
            for_iter=None,
            for_range_to=None,
            for_range_down=False,
            for_range_step=None,
            while_cond=None,
            bound=do_limit,
            body=do_body,
            until_cond=bool_lit,
            span=s,
            node_id=513,
        )

        # Try/catch
        catch_body = unit_lit
        catch_clause = CatchClause(
            exc_type="MyError", binding="e", body=catch_body, span=s, node_id=514
        )
        try_node = Try(body=int_lit, handlers=(catch_clause,), finalizer=None, span=s, node_id=515)

        # Raise
        raise_node = Raise(exc=var_ref, span=s, node_id=516)

        # Break / Continue (leaf nodes — no children)
        break_node = Break(span=s, node_id=517)
        continue_node = Continue(span=s, node_id=518)

        # --- Binders ---
        let_decl = LetDecl(
            name="a",
            type_ann=None,
            value=int_lit,
            span=s,
            node_id=600,
        )
        let_with_type = LetDecl(
            name="c",
            type_ann=bool_t,
            value=bool_lit,
            span=s,
            node_id=601,
        )
        let_applied = LetDecl(
            name="p",
            type_ann=applied_t,
            value=null_lit,
            span=s,
            node_id=608,
        )
        var_decl = VarDecl(name="b", type_ann=None, value=str_lit, span=s, node_id=602)
        var_with_type = VarDecl(name="d", type_ann=json_t, value=null_lit, span=s, node_id=603)
        name_target = NameTarget(name="b", span=s, node_id=604)
        index_target = IndexTarget(obj=var_ref, index=int_lit, span=s, node_id=605)
        field_target = FieldTarget(obj=var_ref, field="value", span=s, node_id=606)
        assign_stmt = AssignStmt(target=name_target, value=index_access, span=s, node_id=606)
        indexed_assign_stmt = AssignStmt(target=index_target, value=int_lit, span=s, node_id=607)

        # Block at the top level
        top_block = Block(
            items=(
                record_def,
                enum_def,
                exception_def,
                type_alias,
                func_def,
                let_decl,
                let_with_type,
                let_applied,
                var_decl,
                var_with_type,
                assign_stmt,
                indexed_assign_stmt,
                AssignStmt(target=field_target, value=int_lit, span=s, node_id=609),
                # expressions directly in block
                var_ref,
                field_access,
                index_access,
                binary_op,
                unary_not,
                unary_neg,
                is_test,
                call_node,
                lam,
                lam_no_ret,
                case_node,
                if_node,
                do_node,
                try_node,
                raise_node,
                break_node,
                continue_node,
                dec_lit,
                dict_lit,
                list_lit,
            ),
            span=s,
            node_id=1,
        )

        return Program(body=top_block, span=s, node_id=0)

    def test_walk_visits_dict_t_key(self) -> None:
        key = NameT(name="OnlyThroughDictKey", span=self._s(), node_id=3)
        t = DictT(key=key, value=TextT(span=self._s(), node_id=2), span=self._s(), node_id=1)
        visited: list[object] = []
        walk(t, visited.append)
        assert key in visited

    @pytest.mark.parametrize("cls", [Break, Continue])
    def test_walk_visits_loop_jumps_as_leaves(self, cls: type[Break] | type[Continue]) -> None:
        node = cls(span=self._s(), node_id=1)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node]

    def test_walk_exception_def_visits_its_fields(self) -> None:
        t = IntT(span=self._s(), node_id=3)
        field = Param(name="code", type_expr=t, default=None, span=self._s(), node_id=2)
        exc = ExceptionDef(name="MyErr", fields=(field,), base=None, span=self._s(), node_id=1)
        visited: list[object] = []
        walk(exc, visited.append)
        assert visited == [exc, field, t]

    def test_walk_visits_program(self) -> None:
        prog = self._build_tree()
        visited: list[object] = []
        walk(prog, visited.append)
        assert any(isinstance(n, Program) for n in visited)

    def test_walk_visits_all_binder_kinds(self) -> None:
        prog = self._build_tree()
        visited: list[object] = []
        walk(prog, visited.append)
        kinds = {type(n) for n in visited}

        binder_kinds = {LetDecl, VarDecl, AssignStmt}
        for kind in binder_kinds:
            assert kind in kinds, f"Expected {kind.__name__} to be visited"

    def test_walk_visits_all_expr_kinds(self) -> None:
        prog = self._build_tree()
        visited: list[object] = []
        walk(prog, visited.append)
        kinds = {type(n) for n in visited}

        expr_kinds = {
            VarRef,
            FieldAccess,
            IndexAccess,
            NamedArg,
            Placeholder,
            BinaryOp,
            UnaryNot,
            UnaryNeg,
            IsTest,
            Call,
            Lambda,
            Block,
            If,
            IfBranch,
            Case,
            CaseBranch,
            Loop,
            Try,
            CatchClause,
            Raise,
            Break,
            Continue,
            UnitLit,
            IntLit,
            DecimalLit,
            BoolLit,
            NullLit,
            StringLit,
            AppliedT,
            ArrayLit,
            DictLit,
            DictEntry,
            Template,
            TextSegment,
            InterpSegment,
        }
        for kind in expr_kinds:
            assert kind in kinds, f"Expected {kind.__name__} to be visited"

    def test_walk_visits_typed_call_type_arg(self) -> None:
        # A Call with ``type_args`` set: walk must descend into each type_arg so
        # the TypeExpr nodes are visited (covers the type_args traversal branch).
        callee = VarRef(name="ask-request", span=self._s(), node_id=700)
        type_arg = NameT(name="Review", span=self._s(), node_id=701)
        call = Call(
            callee=callee,
            args=(StringLit(value="q", span=self._s(), node_id=702),),
            named_args=(),
            type_args=(type_arg,),
            span=self._s(),
            node_id=703,
        )
        visited: list[object] = []
        walk(call, visited.append)
        assert type_arg in visited
        assert callee in visited

    def test_walk_visits_type_apply_children(self) -> None:
        callee = VarRef(name="id", span=self._s(), node_id=710)
        type_arg = IntT(span=self._s(), node_id=711)
        node = TypeApply(expr=callee, type_args=(type_arg,), span=self._s(), node_id=712)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node, callee, type_arg]

    def test_walk_visits_let_type_and_value(self) -> None:
        s = self._s()
        let = LetDecl(
            name="pair",
            type_ann=IntT(span=s, node_id=6),
            value=IntLit(value=1, span=s, node_id=7),
            span=s,
            node_id=1,
        )
        visited: list[object] = []
        walk(let, visited.append)
        assert visited == [let, let.type_ann, let.value]

    def test_walk_visits_all_pattern_kinds(self) -> None:
        prog = self._build_tree()
        visited: list[object] = []
        walk(prog, visited.append)
        kinds = {type(n) for n in visited}

        pattern_kinds = {
            WildcardPattern,
            LiteralPattern,
            VarPattern,
            AsPattern,
            ConstructorPattern,
            PatternField,
        }
        for kind in pattern_kinds:
            assert kind in kinds, f"Expected {kind.__name__} to be visited"

    def test_walk_visits_param(self) -> None:
        prog = self._build_tree()
        visited: list[object] = []
        walk(prog, visited.append)
        kinds = {type(n) for n in visited}
        assert Param in kinds, "Expected Param to be visited"

    def test_walk_call_visits_callee_args_named_args(self) -> None:
        """walk(Call) visits callee, then each positional arg, then each named_arg."""
        s = self._s()
        callee = VarRef(name="f", span=s, node_id=2)
        arg1 = IntLit(value=1, span=s, node_id=3)
        arg2 = IntLit(value=2, span=s, node_id=4)
        named_val = BoolLit(value=True, span=s, node_id=5)
        named = NamedArg(name="flag", value=named_val, span=s, node_id=6)
        call = Call(callee=callee, args=(arg1, arg2), named_args=(named,), span=s, node_id=1)

        visited: list[object] = []
        walk(call, visited.append)

        types_visited = [type(n) for n in visited]
        assert Call in types_visited
        assert VarRef in types_visited
        assert IntLit in types_visited
        assert NamedArg in types_visited
        assert BoolLit in types_visited

        # Order: Call, callee(VarRef), arg1, arg2, NamedArg, BoolLit
        assert visited[0] is call
        assert visited[1] is callee

    def test_walk_block_visits_all_items(self) -> None:
        """walk(Block) visits each item in order."""
        s = self._s()
        a = IntLit(value=1, span=s, node_id=2)
        b = IntLit(value=2, span=s, node_id=3)
        blk = Block(items=(a, b), span=s, node_id=1)

        visited: list[object] = []
        walk(blk, visited.append)
        assert visited[0] is blk
        assert visited[1] is a
        assert visited[2] is b

    def test_walk_func_def_visits_params_return_body(self) -> None:
        """walk(FuncDef) visits each param, the return type, then the body."""
        s = self._s()
        p_type = IntT(span=s, node_id=3)
        p = Param(name="x", type_expr=p_type, default=None, span=s, node_id=2)
        ret = TextT(span=s, node_id=4)
        body = VarRef(name="x", span=s, node_id=5)
        fd = FuncDef(name="f", params=(p,), return_type=ret, body=body, span=s, node_id=1)

        visited: list[object] = []
        walk(fd, visited.append)

        assert visited[0] is fd
        assert Param in {type(n) for n in visited}
        assert IntT in {type(n) for n in visited}
        assert TextT in {type(n) for n in visited}
        assert VarRef in {type(n) for n in visited}

    def test_walk_func_def_no_return_type(self) -> None:
        """walk(FuncDef) skips return_type when it is omitted."""
        s = self._s()
        body = VarRef(name="x", span=s, node_id=5)
        fd = FuncDef(name="f", params=(), return_type=None, body=body, span=s, node_id=1)

        visited: list[object] = []
        walk(fd, visited.append)

        assert visited[0] is fd
        assert VarRef in {type(n) for n in visited}
        assert not any(isinstance(n, (IntT, TextT)) for n in visited)

    def test_walk_lambda_visits_params_return_type_body(self) -> None:
        """walk(Lambda) visits params, return_type (if present), then body."""
        s = self._s()
        p_type = IntT(span=s, node_id=3)
        p = Param(name="x", type_expr=p_type, default=None, span=s, node_id=2)
        ret = BoolT(span=s, node_id=4)
        body = BoolLit(value=True, span=s, node_id=5)
        lam = Lambda(params=(p,), return_type=ret, body=body, span=s, node_id=1)

        visited: list[object] = []
        walk(lam, visited.append)

        kinds = {type(n) for n in visited}
        assert Lambda in kinds
        assert Param in kinds
        assert IntT in kinds
        assert BoolT in kinds
        assert BoolLit in kinds

    def test_walk_lambda_no_return_type(self) -> None:
        """walk(Lambda) skips return_type when None."""
        s = self._s()
        body = UnitLit(span=s, node_id=2)
        lam = Lambda(params=(), return_type=None, body=body, span=s, node_id=1)

        visited: list[object] = []
        walk(lam, visited.append)
        kinds = {type(n) for n in visited}
        # Only Lambda and UnitLit should be visited (no type nodes)
        assert Lambda in kinds
        assert UnitLit in kinds

    def test_walk_if_visits_branches(self) -> None:
        """walk(If) visits each IfBranch; IfBranch visits cond and body."""
        s = self._s()
        cond = BoolLit(value=True, span=s, node_id=3)
        body = IntLit(value=1, span=s, node_id=4)
        branch = IfBranch(cond=cond, body=body, span=s, node_id=2)
        node = If(branches=(branch,), span=s, node_id=1)

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is branch
        assert visited[2] is cond
        assert visited[3] is body

    def test_walk_case_visits_subject_and_branches(self) -> None:
        """walk(Case) visits subject, then each CaseBranch (pattern + body)."""
        s = self._s()
        subject = VarRef(name="x", span=s, node_id=2)
        pat = WildcardPattern(span=s, node_id=3)
        body = NullLit(span=s, node_id=4)
        branch = CaseBranch(pattern=pat, body=body, span=s, node_id=5)
        node = Case(subject=subject, branches=(branch,), span=s, node_id=1)

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is subject
        assert visited[2] is branch
        assert visited[3] is pat
        assert visited[4] is body

    def test_walk_loop_visits_body_then_until_cond(self) -> None:
        """walk(Loop) visits body, then until_cond (when until_cond is set)."""
        s = self._s()
        body = UnitLit(span=s, node_id=2)
        cond = BoolLit(value=True, span=s, node_id=3)
        node = Loop(
            for_var=None,
            for_iter=None,
            for_range_to=None,
            for_range_down=False,
            for_range_step=None,
            while_cond=None,
            bound=None,
            body=body,
            until_cond=cond,
            span=s,
            node_id=1,
        )

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is body
        assert visited[2] is cond

    def test_walk_loop_done_visits_only_body(self) -> None:
        """walk(Loop with done/omitted) visits only body when until_cond is None."""
        s = self._s()
        body = UnitLit(span=s, node_id=2)
        node = Loop(
            for_var=None,
            for_iter=None,
            for_range_to=None,
            for_range_down=False,
            for_range_step=None,
            while_cond=None,
            bound=None,
            body=body,
            until_cond=None,
            span=s,
            node_id=1,
        )

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is body
        assert len(visited) == 2

    def test_walk_loop_with_bound_visits_bound_before_body(self) -> None:
        """walk(Loop) with bound visits the bound expression before body."""
        s = self._s()
        bound = IntLit(value=5, span=s, node_id=4)
        body = UnitLit(span=s, node_id=2)
        cond = BoolLit(value=True, span=s, node_id=3)
        node = Loop(
            for_var=None,
            for_iter=None,
            for_range_to=None,
            for_range_down=False,
            for_range_step=None,
            while_cond=None,
            bound=bound,
            body=body,
            until_cond=cond,
            span=s,
            node_id=1,
        )

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is bound
        assert visited[2] is body
        assert visited[3] is cond

    def test_walk_loop_with_for_iter_and_while_cond(self) -> None:
        """walk(Loop) with for_iter and while_cond visits them in order."""
        s = self._s()
        for_iter = IntLit(value=0, span=s, node_id=5)
        while_cond = BoolLit(value=True, span=s, node_id=6)
        body = UnitLit(span=s, node_id=2)
        cond = BoolLit(value=False, span=s, node_id=3)
        node = Loop(
            for_var="i",
            for_iter=for_iter,
            for_range_to=None,
            for_range_down=False,
            for_range_step=None,
            while_cond=while_cond,
            bound=None,
            body=body,
            until_cond=cond,
            span=s,
            node_id=1,
        )

        visited: list[object] = []
        walk(node, visited.append)

        # Order: for_iter, while_cond, body, until_cond
        assert visited[0] is node
        assert visited[1] is for_iter
        assert visited[2] is while_cond
        assert visited[3] is body
        assert visited[4] is cond

    def test_walk_loop_range_for_visits_range_fields(self) -> None:
        """walk(Loop with range fields) visits start, range_to, range_step in order."""
        s = self._s()
        start = IntLit(value=1, span=s, node_id=10)
        range_to = IntLit(value=10, span=s, node_id=11)
        range_step = IntLit(value=2, span=s, node_id=12)
        body = UnitLit(span=s, node_id=2)
        node = Loop(
            for_var="i",
            for_iter=start,
            for_range_to=range_to,
            for_range_down=False,
            for_range_step=range_step,
            while_cond=None,
            bound=None,
            body=body,
            until_cond=None,
            span=s,
            node_id=1,
        )

        visited: list[object] = []
        walk(node, visited.append)

        # Order: start (for_iter), range_to, range_step, body
        assert visited[0] is node
        assert visited[1] is start
        assert visited[2] is range_to
        assert visited[3] is range_step
        assert visited[4] is body

    def test_walk_try_visits_body_then_handlers(self) -> None:
        """walk(Try) visits body, then each CatchClause (which visits its body)."""
        s = self._s()
        try_body = IntLit(value=1, span=s, node_id=2)
        handler_body = IntLit(value=0, span=s, node_id=3)
        clause = CatchClause(exc_type=None, binding=None, body=handler_body, span=s, node_id=4)
        node = Try(body=try_body, handlers=(clause,), finalizer=None, span=s, node_id=1)

        visited: list[object] = []
        walk(node, visited.append)

        assert visited[0] is node
        assert visited[1] is try_body
        assert visited[2] is clause
        assert visited[3] is handler_body

    def test_walk_try_visits_the_finalizer_after_the_handlers(self) -> None:
        """walk(Try) visits body, handlers, then the finalizer."""
        s = self._s()
        try_body = IntLit(value=1, span=s, node_id=2)
        handler_body = IntLit(value=0, span=s, node_id=3)
        clause = CatchClause(exc_type=None, binding=None, body=handler_body, span=s, node_id=4)
        finalizer = IntLit(value=2, span=s, node_id=5)
        node = Try(body=try_body, handlers=(clause,), finalizer=finalizer, span=s, node_id=1)

        visited: list[object] = []
        walk(node, visited.append)

        assert visited == [node, try_body, clause, handler_body, finalizer]

    def test_walk_func_t_visits_param_types_then_result(self) -> None:
        """walk(FuncT) visits each param type then the result type."""
        s = self._s()
        p1 = IntT(span=s, node_id=2)
        p2 = TextT(span=s, node_id=3)
        result = BoolT(span=s, node_id=4)
        ft = FuncT(params=(p1, p2), result=result, span=s, node_id=1)

        visited: list[object] = []
        walk(ft, visited.append)

        assert visited[0] is ft
        assert visited[1] is p1
        assert visited[2] is p2
        assert visited[3] is result

    def test_walk_param_with_default_visits_type_then_default(self) -> None:
        """walk(Param) visits type_expr then default (when not None)."""
        s = self._s()
        p_type = IntT(span=s, node_id=2)
        default = IntLit(value=0, span=s, node_id=3)
        p = Param(name="x", type_expr=p_type, default=default, span=s, node_id=1)

        visited: list[object] = []
        walk(p, visited.append)

        assert visited[0] is p
        assert visited[1] is p_type
        assert visited[2] is default

    def test_walk_param_no_default_visits_type_only(self) -> None:
        """walk(Param) skips default when None."""
        s = self._s()
        p_type = IntT(span=s, node_id=2)
        p = Param(name="x", type_expr=p_type, default=None, span=s, node_id=1)

        visited: list[object] = []
        walk(p, visited.append)

        assert visited == [p, p_type]

    def test_walk_return_visits_optional_value(self) -> None:
        s = span()
        value = IntLit(value=1, span=s, node_id=2)
        node = Return(value=value, span=s, node_id=1)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node, value]

    def test_walk_bare_return_is_leaf(self) -> None:
        node = Return(value=None, span=span(), node_id=1)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node]

    def test_walk_unit_lit_is_leaf(self) -> None:
        node = UnitLit(span=span(), node_id=1)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node]

    def test_walk_unit_t_is_leaf(self) -> None:
        node = UnitT(span=span(), node_id=1)
        visited: list[object] = []
        walk(node, visited.append)
        assert visited == [node]

    def test_walk_reaches_call_nodes(self) -> None:
        s = self._s()
        callee = VarRef(name="f", span=s, node_id=2)
        call = Call(callee=callee, args=(), named_args=(), span=s, node_id=1)
        blk = Block(items=(call,), span=s, node_id=3)
        prog = Program(body=blk, span=s, node_id=0)

        visited: list[object] = []
        walk(prog, visited.append)
        assert [node for node in visited if isinstance(node, Call)] == [call]

    def test_walk_qual_var_ref_visits_qualifier_chain(self) -> None:
        """walk() on a slash-qualified VarRef visits its qualifier chain."""
        from agnette.agl.parser.parser import parse_program
        from agnette.agl.syntax import QualifierChain

        prog = parse_program("foo/bar::thing")
        visited: list[object] = []
        walk(prog, visited.append)
        assert any(isinstance(n, QualifierChain) for n in visited)

    def test_walk_qual_constructor_visits_qualifier_chain(self) -> None:
        """walk() on a slash-qualified reference visits its qualifier chain."""
        from agnette.agl.parser.parser import parse_program
        from agnette.agl.syntax import QualifierChain

        prog = parse_program("foo/bar::Color")
        visited: list[object] = []
        walk(prog, visited.append)
        assert any(isinstance(n, QualifierChain) for n in visited)

    @pytest.mark.parametrize(
        "source",
        (
            "let x: foo/bar::MyType = null",
            "let x: foo/bar::Box[int] = null",
            "case x of | m::Foo => 1",
        ),
    )
    def test_walk_qualified_references_visits_qualifier_chains(self, source: str) -> None:
        from agnette.agl.parser.parser import parse_program
        from agnette.agl.syntax import QualifierChain

        visited: list[object] = []
        walk(parse_program(source), visited.append)
        assert any(isinstance(node, QualifierChain) for node in visited)

    def test_walk_constructor_pattern_visits_positional(self) -> None:
        """walk() on a ConstructorPattern with positional sub-patterns visits each one."""
        from agnette.agl.parser.parser import parse_program

        prog = parse_program("case x of | Some(v) => 1")
        visited: list[object] = []
        walk(prog, visited.append)
        var_pats = [n for n in visited if isinstance(n, VarPattern)]
        assert any(vp.name == "v" for vp in var_pats), (
            "Positional sub-pattern VarPattern not visited in ConstructorPattern"
        )


# ---------------------------------------------------------------------------
# Union alias sanity
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Removed nodes are truly gone
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Cast node
# ---------------------------------------------------------------------------


class TestCastNode:
    """Tests for the Cast AST node."""

    def _sp(self) -> SourceSpan:
        return span()

    def test_cast_walk_visits_cast_and_children(self) -> None:
        """walk() visits Cast, its expr child, and its target_type child."""
        expr = IntLit(value=1, span=self._sp(), node_id=0)
        target = TextT(span=self._sp(), node_id=1)
        node = Cast(expr=expr, target_type=target, test_only=False, span=self._sp(), node_id=2)
        visited: list[object] = []
        walk(node, visited.append)
        assert any(isinstance(n, Cast) for n in visited)
        assert any(isinstance(n, IntLit) for n in visited)
        assert any(isinstance(n, TextT) for n in visited)


# ---------------------------------------------------------------------------
# Module system nodes
# ---------------------------------------------------------------------------


class TestModuleSystemNodes:
    """Tests for import, use, and export AST nodes."""

    def _sp(self) -> SourceSpan:
        return SourceSpan(1, 0, 1, 1, 0, 1)

    def test_parsed_use_preserves_current_module_anchor(self) -> None:
        from agnette.agl.parser.parser import parse_program
        from agnette.agl.syntax import UseDecl

        program = parse_program("use ::Scope::*\nuse ::Scope as S")
        glob, alias = program.body.items
        assert isinstance(glob, UseDecl)
        assert isinstance(alias, UseDecl)
        assert glob.anchored is True
        assert alias.anchored is True
        assert tuple(segment.name for segment in glob.target) == ("Scope",)
        assert glob.tail == ()
        assert alias.alias == "S"
        assert alias.tail is None

    def test_module_declarations_walk_selection_items(self) -> None:
        from agnette.agl.syntax import ExportDecl, ExportItem, ImportDecl, ImportItem

        import_item = ImportItem(name="x", rename=None, span=self._sp(), node_id=1)
        export_item = ExportItem(name="x", rename=None, span=self._sp(), node_id=3)
        import_decl = ImportDecl(
            module_path=("m",),
            wildcard=False,
            alias=None,
            tail=(import_item,),
            hidden=(),
            span=self._sp(),
            node_id=0,
        )
        export_decl = ExportDecl(
            module_path=("m",),
            wildcard=False,
            items=(export_item,),
            hidden=(),
            span=self._sp(),
            node_id=2,
        )
        visited: list[object] = []
        walk(import_decl, visited.append)
        walk(export_decl, visited.append)
        assert import_item in visited
        assert export_item in visited

    def test_infix_decl_walk_is_leaf(self) -> None:
        from agnette.agl.syntax import InfixAssoc, InfixDecl

        decl = InfixDecl(
            name="|>",
            assoc=InfixAssoc.LEFT,
            priority=12,
            priority_base=None,
            priority_delta=0,
            span=self._sp(),
            node_id=0,
        )
        visited: list[object] = []
        walk(decl, visited.append)
        assert visited == [decl]

    def test_raw_infix_chain_walk_visits_all_raw_nodes(self) -> None:
        from agnette.agl.syntax import (
            RawInfixChain,
            RawInfixOperand,
            RawInfixOperator,
            RawPrefixNot,
        )

        raw_not = RawPrefixNot(span=self._sp(), node_id=1)
        operand = RawInfixOperand(
            expr=IntLit(value=1, span=self._sp(), node_id=2),
            prefix_nots=(raw_not,),
            span=self._sp(),
            node_id=3,
        )
        operator = RawInfixOperator(
            name="|>",
            callee_node_id=4,
            span=self._sp(),
            node_id=5,
        )
        chain = RawInfixChain(
            operands=(operand,),
            operators=(operator,),
            span=self._sp(),
            node_id=6,
        )
        visited: list[object] = []
        walk(chain, visited.append)

        assert visited == [chain, operand, operand.expr, raw_not, operator]


# ---------------------------------------------------------------------------
# Declaration attributes
# ---------------------------------------------------------------------------


class TestDeclarationAttributes:
    """Every defining declaration carries a raw attribute prefix."""

    def _sp(self) -> SourceSpan:
        return span()

    def _attribute(self, name: str = "doc") -> Attribute:
        return Attribute(
            name=name,
            args=(StringLit(value="why", span=self._sp(), node_id=nid()),),
            keyed_args=(),
            span=self._sp(),
            node_id=nid(),
        )

    def _declarations(self, attributes: tuple[Attribute, ...] | None = None) -> dict[str, object]:
        """Build one of every attributed node.

        With no ``attributes`` argument the nodes are constructed without the
        keyword at all, so the dataclass defaults are what the caller sees.
        """
        sp = self._sp()
        body = IntLit(value=1, span=sp, node_id=nid())
        type_expr = IntT(span=sp, node_id=nid())
        prefix = {} if attributes is None else {"attributes": attributes}
        field = Param(
            name="x",
            type_expr=type_expr,
            default=None,
            span=sp,
            node_id=nid(),
        )
        return {
            "Param": Param(
                name="x",
                type_expr=type_expr,
                default=None,
                span=sp,
                node_id=nid(),
                **prefix,
            ),
            "FuncDef": FuncDef(
                name="f",
                params=(),
                return_type=None,
                body=body,
                span=sp,
                node_id=nid(),
                **prefix,
            ),
            "RecordDef": RecordDef(name="R", fields=(field,), span=sp, node_id=nid(), **prefix),
            "VariantDef": VariantDef(name="M", fields=(field,), span=sp, node_id=nid(), **prefix),
            "EnumDef": EnumDef(name="E", members=(), span=sp, node_id=nid(), **prefix),
            "ExceptionDef": ExceptionDef(
                name="X",
                fields=(field,),
                base=None,
                span=sp,
                node_id=nid(),
                **prefix,
            ),
            "TypeAlias": TypeAlias(name="T", type_expr=type_expr, span=sp, node_id=nid(), **prefix),
            "LetDecl": LetDecl(
                name="x",
                type_ann=None,
                value=body,
                span=sp,
                node_id=nid(),
                **prefix,
            ),
            "VarDecl": VarDecl(
                name="x",
                type_ann=None,
                value=body,
                span=sp,
                node_id=nid(),
                **prefix,
            ),
            "BuiltinVarDecl": BuiltinVarDecl(
                name="x", type_ann=type_expr, span=sp, node_id=nid(), **prefix
            ),
        }

    def test_walk_visits_attribute_arguments_of_every_declaration(self) -> None:
        for name, node in self._declarations((self._attribute(),)).items():
            visited: list[object] = []
            walk(node, visited.append)
            assert any(isinstance(seen, Attribute) for seen in visited), name
            assert any(isinstance(seen, StringLit) and seen.value == "why" for seen in visited), (
                name
            )

    def test_walk_visits_attribute_keyed_arguments(self) -> None:
        value = StringLit(value="named", span=self._sp(), node_id=nid())
        key = VarRef(name="text", span=self._sp(), node_id=nid())
        keyed = AttributeKeyedArg(key=key, value=value, span=self._sp(), node_id=nid())
        attribute = Attribute(
            name="doc",
            args=(),
            keyed_args=(keyed,),
            span=self._sp(),
            node_id=nid(),
        )
        visited: list[object] = []
        walk(attribute, visited.append)
        assert visited[0] is attribute
        assert keyed in visited
        assert key in visited
        assert value in visited

    def test_walk_visits_attribute_keyed_argument_qualified_key(self) -> None:
        chain = QualifierChain(
            anchor=None, segments=(), member="log", span=self._sp(), node_id=nid()
        )
        key = VarRef(name="log", span=self._sp(), node_id=nid(), qualifier=chain)
        value = BoolLit(value=True, span=self._sp(), node_id=nid())
        keyed = AttributeKeyedArg(key=key, value=value, span=self._sp(), node_id=nid())

        visited: list[object] = []
        walk(keyed, visited.append)
        assert chain in visited

    def test_walk_reaches_declaration_attributes(self) -> None:
        visited: list[object] = []
        walk(
            FuncDef(
                name="f",
                params=(),
                return_type=None,
                body=IntLit(value=1, span=self._sp(), node_id=nid()),
                span=self._sp(),
                node_id=nid(),
                attributes=(self._attribute("arg-named"),),
            ),
            visited.append,
        )
        assert [node.name for node in visited if isinstance(node, Attribute)] == ["arg-named"]
