import pytest
from saichallenger.common.sai import Sai
from saichallenger.common.sai_data import SaiObjType

NULL_OID = "oid:0x0"


@pytest.fixture(scope="module", autouse=True)
def skip_all(testbed_instance):
    testbed = testbed_instance
    if testbed is not None and len(testbed.npu) != 1:
        pytest.skip('invalid for "{}" testbed'.format(testbed.name))


def port_serdes_id(npu, port_oid):
    status, data = npu.get(port_oid, ["SAI_PORT_ATTR_PORT_SERDES_ID"], do_assert=False)
    if status == "SAI_STATUS_SUCCESS" and data.oid() != NULL_OID:
        return data.oid()
    return NULL_OID


def create_port_serdes(npu, port_oid):
    return npu.create(SaiObjType.PORT_SERDES, ["SAI_PORT_SERDES_ATTR_PORT_ID", port_oid])


def ensure_port_serdes(npu, port_oid):
    """Return (serdes_oid, created). Reuse an implicit SerDes when the port already has one."""
    existing = port_serdes_id(npu, port_oid)
    if existing != NULL_OID:
        return existing, False
    return create_port_serdes(npu, port_oid), True


def restore_port_serdes_presence(npu, port_oid, had_serdes):
    """Restore whether the port had a SerDes before a test (new OID is fine if one existed)."""
    current = port_serdes_id(npu, port_oid)
    if had_serdes:
        if current == NULL_OID:
            create_port_serdes(npu, port_oid)
        return

    if current != NULL_OID:
        status = npu.remove(current, do_assert=False)
        assert status == "SAI_STATUS_SUCCESS"


@pytest.fixture
def port_serdes_oid(npu):
    serdes_oid, created = ensure_port_serdes(npu, npu.port_oids[0])
    yield serdes_oid
    if created:
        npu.remove(serdes_oid)


UNSUPPORTED_GET_ATTRS = {
    "SAI_PORT_SERDES_ATTR_CUSTOM_COLLECTION",
    "SAI_PORT_SERDES_ATTR_RX_FFE_TAPS_LIST",
    "SAI_PORT_SERDES_ATTR_TX_FIR_TAPS_LIST",
    "SAI_PORT_SERDES_ATTR_RX_DFE_TAPS_LIST",
}

port_serdes_attrs = [
    (attr, attr_type)
    for attr, attr_type in Sai.get_obj_attrs(SaiObjType.PORT_SERDES)
    if attr not in UNSUPPORTED_GET_ATTRS
]


@pytest.mark.parametrize(
    "attr,attr_type",
    port_serdes_attrs,
)
def test_get_attr(npu, port_serdes_oid, attr, attr_type):
    status, _ = npu.get_by_type(port_serdes_oid, attr, attr_type, do_assert=False)
    npu.assert_status_success(status)


def test_initial_port_serdes_id(npu):
    for port_oid in npu.port_oids:
        serdes_oid = port_serdes_id(npu, port_oid)
        if serdes_oid == NULL_OID:
            continue
        assert npu.get(serdes_oid, ["SAI_PORT_SERDES_ATTR_PORT_ID"]).oid() == port_oid


def test_recreate_port_serdes(npu):
    port_oid = npu.port_oids[0]
    had_serdes = port_serdes_id(npu, port_oid) != NULL_OID
    try:
        existing = port_serdes_id(npu, port_oid)
        if existing != NULL_OID:
            assert npu.get(existing, ["SAI_PORT_SERDES_ATTR_PORT_ID"]).oid() == port_oid
            assert npu.get(port_oid, ["SAI_PORT_ATTR_PORT_SERDES_ID"]).oid() == existing
            status = npu.remove(existing, do_assert=False)
            assert status == "SAI_STATUS_SUCCESS"
            assert port_serdes_id(npu, port_oid) == NULL_OID

        serdes_oid = create_port_serdes(npu, port_oid)
        try:
            assert npu.get(serdes_oid, ["SAI_PORT_SERDES_ATTR_PORT_ID"]).oid() == port_oid
            assert npu.get(port_oid, ["SAI_PORT_ATTR_PORT_SERDES_ID"]).oid() == serdes_oid
        finally:
            status = npu.remove(serdes_oid, do_assert=False)
            assert status == "SAI_STATUS_SUCCESS"

        assert port_serdes_id(npu, port_oid) == NULL_OID
    finally:
        restore_port_serdes_presence(npu, port_oid, had_serdes)


def test_create_port_serdes_without_port_id(npu):
    status, oid = npu.create(SaiObjType.PORT_SERDES, [], do_assert=False)
    try:
        assert status == "SAI_STATUS_MANDATORY_ATTRIBUTE_MISSING"
    finally:
        if status == "SAI_STATUS_SUCCESS":
            npu.remove(oid, do_assert=False)


def test_create_port_serdes_with_invalid_port_id(npu):
    status, oid = npu.create(SaiObjType.PORT_SERDES, ["SAI_PORT_SERDES_ATTR_PORT_ID", NULL_OID], do_assert=False)
    try:
        assert status in (
            "SAI_STATUS_INVALID_ATTR_VALUE_0",
            "SAI_STATUS_INVALID_PARAMETER",
        )
    finally:
        if status == "SAI_STATUS_SUCCESS":
            npu.remove(oid, do_assert=False)


def test_create_second_serdes_for_same_port(npu):
    port_oid = npu.port_oids[0]
    first_serdes_oid = port_serdes_id(npu, port_oid)
    first_created = False
    if first_serdes_oid == NULL_OID:
        first_serdes_oid = create_port_serdes(npu, port_oid)
        first_created = True

    status = None
    second_serdes_oid = None
    try:
        status, second_serdes_oid = npu.create(
            SaiObjType.PORT_SERDES,
            ["SAI_PORT_SERDES_ATTR_PORT_ID", port_oid],
            do_assert=False,
        )
        if status == "SAI_STATUS_OBJECT_IN_USE":
            assert npu.get(port_oid, ["SAI_PORT_ATTR_PORT_SERDES_ID"]).oid() == first_serdes_oid
    finally:
        if status == "SAI_STATUS_SUCCESS" and second_serdes_oid is not None:
            npu.remove(second_serdes_oid, do_assert=False)
        if first_created:
            npu.remove(first_serdes_oid, do_assert=False)

    if status == "SAI_STATUS_SUCCESS" and npu.libsaivs:
        pytest.xfail("saivs allows a second PORT_SERDES for the same port")
    assert status == "SAI_STATUS_OBJECT_IN_USE"
    assert port_serdes_id(npu, port_oid) == first_serdes_oid


def test_set_port_id_after_serdes_create(npu):
    if len(npu.port_oids) < 2:
        pytest.skip("testbed does not have at least two ports")

    port_oid = npu.port_oids[0]
    another_port_oid = npu.port_oids[1]
    serdes_oid, created = ensure_port_serdes(npu, port_oid)
    try:
        status = npu.set(serdes_oid, ["SAI_PORT_SERDES_ATTR_PORT_ID", another_port_oid], do_assert=False)
        assert status in (
            "SAI_STATUS_INVALID_ATTRIBUTE_0",
            "SAI_STATUS_INVALID_PARAMETER",
        )
        assert npu.get(serdes_oid, ["SAI_PORT_SERDES_ATTR_PORT_ID"]).oid() == port_oid
    finally:
        if created:
            npu.remove(serdes_oid)


def test_set_create_only_lane_attribute(npu):
    port_oid = npu.port_oids[0]
    serdes_oid, created = ensure_port_serdes(npu, port_oid)
    try:
        get_status, _ = npu.get_by_type(
            serdes_oid,
            "SAI_PORT_SERDES_ATTR_TX_FIR_MAIN",
            "sai_s32_list_t",
            do_assert=False,
        )
        if get_status != "SAI_STATUS_SUCCESS":
            npu.assert_status_success(get_status)

        status, data = npu.get_by_type(port_oid, "SAI_PORT_ATTR_HW_LANE_LIST", "sai_u32_list_t", do_assert=False)
        assert status == "SAI_STATUS_SUCCESS"
        status = npu.set(
            serdes_oid,
            ["SAI_PORT_SERDES_ATTR_TX_FIR_MAIN", npu.make_list(len(data.to_list()), "10")],
            do_assert=False,
        )
        assert status in (
            "SAI_STATUS_INVALID_ATTRIBUTE_0",
            "SAI_STATUS_INVALID_PARAMETER",
        )
    finally:
        if created:
            npu.remove(serdes_oid)


def test_remove_port_referenced_by_serdes(npu):
    used_lanes = set()
    for existing_port_oid in npu.port_oids:
        status, data = npu.get_by_type(existing_port_oid, "SAI_PORT_ATTR_HW_LANE_LIST", "sai_u32_list_t", do_assert=False)
        if status == "SAI_STATUS_SUCCESS":
            used_lanes.update(int(lane) for lane in data.to_list())
    if not used_lanes:
        pytest.skip("ports have no hardware lanes")

    template = npu.port_oids[0]
    port_attrs = [
        "SAI_PORT_ATTR_HW_LANE_LIST", npu.make_list(1, str(max(used_lanes) + 1)),
    ]
    for attr in (
        "SAI_PORT_ATTR_SPEED",
        "SAI_PORT_ATTR_AUTO_NEG_MODE",
        "SAI_PORT_ATTR_FEC_MODE",
    ):
        status, data = npu.get(template, [attr], do_assert=False)
        if status == "SAI_STATUS_SUCCESS":
            port_attrs.extend([attr, data.value()])

    port_oid = npu.create(SaiObjType.PORT, port_attrs)

    serdes_oid = port_serdes_id(npu, port_oid)
    remove_status = None
    try:
        if serdes_oid == NULL_OID:
            serdes_oid = create_port_serdes(npu, port_oid)
        remove_status = npu.remove(port_oid, do_assert=False)
    finally:
        if serdes_oid != NULL_OID:
            assert npu.remove(serdes_oid, do_assert=False) == "SAI_STATUS_SUCCESS"
        assert npu.remove(port_oid, do_assert=False) == "SAI_STATUS_SUCCESS"

    assert remove_status == "SAI_STATUS_OBJECT_IN_USE"